from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import Mock, patch
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asmr_marked as app


class TrackwiseProcessingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.staging = self.root / "Music" / "asmr" / ".asmr-staging"
        self.staging.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_capacity_threshold_blocks_starting_the_next_track(self):
        self.assertTrue(
            app.should_pause_next_track_start(
                app.STAGING_LIMIT_BYTES,
                app.MIN_FREE_DISK_BYTES * 2,
                app.LIMIT_BYTES - 1,
            )
        )
        self.assertFalse(
            app.should_pause_next_track_start(
                app.STAGING_LIMIT_BYTES - 1,
                app.MIN_FREE_DISK_BYTES,
                app.LIMIT_BYTES - 1,
            )
        )

    def test_shared_limit_and_physical_reserve_still_block_next_track(self):
        self.assertTrue(
            app.should_pause_next_track_start(
                0, app.MIN_FREE_DISK_BYTES, app.LIMIT_BYTES
            )
        )
        self.assertTrue(
            app.should_pause_next_track_start(
                0, app.MIN_FREE_DISK_BYTES - 1, 0
            )
        )

    def test_track_output_path_preserves_native_music_formats_and_converts_others(self):
        self.assertEqual(
            app.track_output_relative_path({"path": "folder/01.M4A"}),
            "folder/01.M4A",
        )
        self.assertEqual(
            app.track_output_relative_path({"path": "folder/02.wav"}),
            "folder/02.m4a",
        )
        self.assertEqual(
            app.track_output_relative_path({"path": "folder/03.mp3"}),
            "folder/03.mp3",
        )

    def test_track_output_path_rejects_parent_traversal(self):
        with self.assertRaises(RuntimeError):
            app.track_output_relative_path({"path": "../outside.wav"})

    def test_hash_check_temporarily_enables_only_the_current_track_and_restores_manifest(self):
        work_dir = self.staging / "RJ123456"
        work_dir.mkdir()
        recover_path = work_dir / ".recover"
        original = [
            {
                "path": "01.wav",
                "url": "https://example.invalid/01",
                "should_download": True,
                "fileId": 1,
            },
            {
                "path": "02.wav",
                "url": "https://example.invalid/02",
                "should_download": True,
                "fileId": 2,
            },
        ]
        app.atomic_write_json(recover_path, original)

        def fake_check(_asmr, _source_ref):
            current = json.loads(recover_path.read_text(encoding="utf-8"))
            self.assertEqual(
                [row["path"] for row in current if row["should_download"]],
                ["02.wav"],
            )
            return True, "verified", "verified", 0

        with patch.object(app, "check_with_asmr", side_effect=fake_check):
            success, output = app.check_single_track_with_asmr(
                "asmr",
                "RJ123456",
                work_dir,
                {"path": "02.wav"},
            )

        self.assertTrue(success)
        self.assertEqual(output, "verified")
        self.assertEqual(
            json.loads(recover_path.read_text(encoding="utf-8")),
            original,
        )

    def test_hash_check_restores_manifest_when_checker_raises(self):
        work_dir = self.staging / "RJ654321"
        work_dir.mkdir()
        recover_path = work_dir / ".recover"
        original = [
            {"path": "01.wav", "url": "https://example.invalid/01", "should_download": True, "fileId": 1},
            {"path": "02.wav", "url": "https://example.invalid/02", "should_download": True, "fileId": 2},
        ]
        app.atomic_write_json(recover_path, original)

        with patch.object(
            app, "check_with_asmr", side_effect=RuntimeError("simulated checker failure")
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated checker failure"):
                app.check_single_track_with_asmr(
                    "asmr", "RJ654321", work_dir, {"path": "01.wav"}
                )

        self.assertEqual(
            json.loads(recover_path.read_text(encoding="utf-8")),
            original,
        )

    def test_trackwise_work_phase_is_resumable_even_when_conversion_is_disallowed(self):
        work_dir = self.staging / "RJ123456"
        work_dir.mkdir()
        items = [{"id": 123456}]
        state = {
            "works": {
                "123456": {
                    "phase": "trackwise",
                    "source_ref": "RJ123456",
                }
            }
        }
        self.assertEqual(
            app.ready_staged_work_items(
                items, state, self.staging, allow_conversion=False
            ),
            items,
        )

    def test_only_other_managed_aria2_tasks_are_paused(self):
        current = self.staging / "RJ123456" / "01.wav"
        other = self.staging / "RJ123456" / "02.wav"
        outside = self.root / "Downloads" / "unrelated.wav"
        tasks = [
            {"gid": "current", "status": "waiting", "files": [{"path": str(current)}]},
            {"gid": "other", "status": "active", "files": [{"path": str(other)}]},
            {"gid": "outside", "status": "active", "files": [{"path": str(outside)}]},
        ]
        rpc = Mock()
        rpc.call.side_effect = lambda method, _params: (
            {"status": "paused"} if method == "aria2.tellStatus" else None
        )

        with patch.object(app, "STAGING_EXPECTED", self.staging), patch.object(
            app, "aria2_active_waiting_tasks", return_value=tasks
        ):
            app.pause_other_staging_aria2_tasks(rpc, current)

        self.assertEqual(
            [call.args for call in rpc.call.call_args_list],
            [
                ("aria2.forcePause", ["other"]),
                ("aria2.tellStatus", ["other", ["status"]]),
            ],
        )

    def test_paused_current_track_task_is_resumed_by_exact_gid(self):
        current = self.staging / "RJ123456" / "01.wav"
        rpc = Mock()
        with patch.object(
            app,
            "aria2_tasks_for_paths",
            return_value={
                app.normalize_aria2_path(current): [
                    {"gid": "current-gid", "status": "paused"}
                ]
            },
        ):
            self.assertTrue(app.resume_aria2_track_task(rpc, current))
        rpc.call.assert_called_once_with("aria2.unpause", ["current-gid"])

    def test_invalid_one_track_recover_manifest_is_refreshed_to_full_list(self):
        work_dir = self.staging / "RJ246810"
        work_dir.mkdir()
        recover_path = work_dir / ".recover"
        original_partial = [
            {
                "path": "01.wav",
                "url": "https://example.invalid/01",
                "should_download": True,
                "fileId": 1,
            },
            {
                "path": "02.wav",
                "url": "https://example.invalid/02",
                "should_download": False,
                "fileId": 2,
            },
        ]
        full = [
            {**original_partial[0], "should_download": True},
            {**original_partial[1], "should_download": True},
        ]
        app.atomic_write_json(recover_path, original_partial)

        with patch.object(
            app, "ensure_recovery_manifest_with_retries",
            side_effect=lambda _asmr, _ref, _dir, _selected: app.atomic_write_json(
                recover_path, full
            ),
        ) as refresh:
            app.ensure_trackwise_recover_manifest(
                "asmr", "RJ246810", work_dir,
                [{"path": "01.wav"}, {"path": "02.wav"}],
            )

        refresh.assert_called_once()
        self.assertEqual(
            json.loads(recover_path.read_text(encoding="utf-8")),
            full,
        )

    def test_valid_full_recover_manifest_is_not_refreshed(self):
        work_dir = self.staging / "RJ135790"
        work_dir.mkdir()
        recover_path = work_dir / ".recover"
        full = [
            {"path": "01.wav", "url": "https://example.invalid/01", "should_download": True},
            {"path": "02.wav", "url": "https://example.invalid/02", "should_download": True},
        ]
        app.atomic_write_json(recover_path, full)
        selected = [{"path": "01.wav"}, {"path": "02.wav"}]
        with patch.object(app, "ensure_recovery_manifest_with_retries") as refresh:
            app.ensure_trackwise_recover_manifest(
                "asmr", "RJ135790", work_dir, selected
            )
        refresh.assert_not_called()

    def test_managed_track_path_rejects_symlink_component(self):
        root = self.staging / "RJ123456"
        root.mkdir()
        external = self.root / "external"
        external.mkdir()
        link = root / "linked"
        link.symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "符号链接"):
            app.assert_managed_track_path_has_no_symlinks(
                root, "linked/01.wav", "暂存音轨"
            )

    def test_multiple_live_aria2_jobs_for_one_track_are_rejected(self):
        path = self.staging / "RJ123456" / "01.wav"
        with patch.object(
            app, "aria2_tasks_for_paths",
            return_value={
                app.normalize_aria2_path(path): [
                    {"gid": "one", "status": "paused"},
                    {"gid": "two", "status": "waiting"},
                ]
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "多个活动/暂停任务"):
                app.resume_aria2_track_task(Mock(), path)

    def test_wait_existing_single_track_task_unpauses_then_waits_exact_path(self):
        path = self.staging / "RJ123456" / "01.wav"
        rpc = Mock()
        with (
            patch.object(
                app, "aria2_tasks_for_paths",
                return_value={
                    app.normalize_aria2_path(path): [
                        {"gid": "track-gid", "status": "paused"}
                    ]
                },
            ),
            patch.object(app, "resume_aria2_track_task", return_value=True) as resume,
            patch.object(app, "wait_aria2_paths") as wait,
        ):
            self.assertTrue(app.wait_existing_single_track_task(rpc, path))
        resume.assert_called_once_with(rpc, path)
        wait.assert_called_once_with(rpc, [path])



    def test_current_staged_track_finishes_over_quota_before_next_track_starts(self):
        target = self.root / "Music" / "asmr"
        target.mkdir(parents=True, exist_ok=True)
        stage_work = self.staging / "RJ123456"
        stage_work.mkdir()
        first_source = stage_work / "01.wav"
        first_source.write_bytes(b"first-track")
        second_source = stage_work / "02.wav"

        selected = [
            {"path": "01.wav", "title": "Track 1"},
            {"path": "02.wav", "title": "Track 2"},
        ]
        state = {
            "works": {"123456": {"phase": "new"}},
            "music_files": {},
        }
        imported = []

        def fake_convert(stage_dir, tracks, *_args, **_kwargs):
            source = stage_dir / tracks[0]["path"]
            output = source.with_suffix(".m4a")
            output.write_bytes(b"converted-track")
            source.unlink()
            return 1, 0

        def fake_import_batch(paths, manifest, _state, _asmrone, **_limits):
            for path in paths:
                key = str(path.resolve())
                manifest[key] = {
                    "persistent_id": path.stem,
                    "cloud_status": "uploaded",
                    "local_removed": True,
                    "done": True,
                }
                path.unlink()
                imported.append(path)
            return 1, True

        with (
            patch.object(app, "TARGET_EXPECTED", target),
            patch.object(app, "STAGING_EXPECTED", self.staging),
            patch.object(app, "DOWNLOADS_EXPECTED", self.root / "Downloads"),
            patch.object(app, "fetch_work", return_value=({"title": "Album", "source_id": "RJ123456"}, selected)),
            patch.object(app, "select_audio_tracks", return_value=selected),
            patch.object(app, "get_meta_values", return_value=("Album", ["Artist"])),
            patch.object(app, "build_comment_additions", return_value=([], [])),
            patch.object(app, "composer_tag_text", return_value=None),
            patch.object(app, "genre_from_age_category", return_value="General"),
            patch.object(app, "ensure_trackwise_recover_manifest"),
            patch.object(app, "aria2_tasks_for_paths", return_value={}),
            patch.object(app, "download_and_verify_single_track") as download,
            patch.object(app, "download_original_cover", return_value=stage_work / ".asmrone-main-cover.jpg"),
            patch.object(app, "apply_audio_metadata_and_cover", side_effect=fake_convert),
            patch.object(app, "finalize_converted_sources"),
            patch.object(app, "import_and_release_upload_batches", side_effect=fake_import_batch),
            patch.object(
                app, "batch_track_confirmed_and_released",
                side_effect=lambda path, manifest: bool(
                    manifest.get(str(path.resolve()), {}).get("done")
                ),
            ),
            patch.object(
                app, "storage_pressure_snapshot",
                return_value=(
                    app.STAGING_LIMIT_BYTES + 1,
                    app.MIN_FREE_DISK_BYTES + 1,
                    app.LIMIT_BYTES - 1,
                ),
            ) as snapshot,
            patch.object(app, "save_state"),
        ):
            with self.assertRaises(app.TrackwiseBackpressureReached):
                app.process_trackwise_work(
                    {"id": 123456},
                    asmr="asmr",
                    asmrone="asmrone",
                    rpc=Mock(),
                    manager_cfg={},
                    target=target,
                    staging=self.staging,
                    state=state,
                    username="user",
                    api_base="https://example.invalid/api/",
                )

        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0].name, "01.m4a")
        self.assertFalse(imported[0].exists())
        self.assertFalse(second_source.exists())
        download.assert_called_once()
        self.assertEqual(download.call_args.args[-2]["path"], "01.wav")
        self.assertEqual(snapshot.call_count, 2)
        self.assertEqual(
            state["works"]["123456"]["trackwise_tracks"]["01.wav"]["completed"],
            True,
        )



    def test_trackwise_prepares_multiple_tracks_then_uploads_one_configured_batch(self):
        target = self.root / "Music" / "asmr"
        target.mkdir(parents=True, exist_ok=True)
        stage_work = self.staging / "RJ654321"
        stage_work.mkdir()
        first_source = stage_work / "01.wav"
        first_source.write_bytes(b"first-source")

        selected = [
            {"path": "01.wav", "title": "Track 1"},
            {"path": "02.wav", "title": "Track 2"},
        ]
        work = {"title": "Album", "source_id": "RJ654321"}
        state = {
            "works": {"654321": {"phase": "new"}},
            "music_files": {},
        }
        imported_batches = []
        downloads = []

        def fake_download(_asmr, _ref, stage_dir, _selected, track, _rpc):
            path = stage_dir / track["path"]
            path.write_bytes((track["title"] + " source").encode())
            downloads.append(path)

        def fake_convert(stage_dir, tracks, *_args, **_kwargs):
            source = stage_dir / tracks[0]["path"]
            output = source.with_suffix(".m4a")
            output.write_bytes(("converted " + source.name).encode())
            source.unlink()
            return 1, 0

        def fake_import_batch(paths, manifest, _state, _asmrone, **limits):
            imported_batches.append([Path(path) for path in paths])
            self.assertEqual(limits["max_tracks"], app.UPLOAD_BATCH_MAX_TRACKS)
            self.assertEqual(limits["max_bytes"], app.UPLOAD_BATCH_MAX_BYTES)
            for path in paths:
                key = str(path.resolve())
                manifest[key] = {
                    "persistent_id": path.stem,
                    "cloud_status": "uploaded",
                    "local_removed": True,
                    "done": True,
                }
                path.unlink()
            return 1, True

        test_patches = [
            patch.object(app, "TARGET_EXPECTED", target),
            patch.object(app, "STAGING_EXPECTED", self.staging),
            patch.object(app, "DOWNLOADS_EXPECTED", self.root / "Downloads"),
            patch.object(app, "fetch_work", return_value=(work, selected)),
            patch.object(app, "select_audio_tracks", return_value=selected),
            patch.object(app, "get_meta_values", return_value=("Album", ["Artist"])),
            patch.object(app, "build_comment_additions", return_value=([], [])),
            patch.object(app, "composer_tag_text", return_value=None),
            patch.object(app, "genre_from_age_category", return_value="General"),
            patch.object(app, "ensure_trackwise_recover_manifest"),
            patch.object(app, "aria2_tasks_for_paths", return_value={}),
            patch.object(app, "download_and_verify_single_track", side_effect=fake_download),
            patch.object(app, "download_original_cover", return_value=stage_work / ".cover.jpg"),
            patch.object(app, "apply_audio_metadata_and_cover", side_effect=fake_convert),
            patch.object(app, "finalize_converted_sources"),
            patch.object(app, "import_and_release_upload_batches", side_effect=fake_import_batch),
            patch.object(app, "batch_track_confirmed_and_released", side_effect=lambda p, m: bool(m.get(str(p.resolve()), {}).get("done"))),
            patch.object(app, "storage_pressure_snapshot", return_value=(0, app.MIN_FREE_DISK_BYTES + 1, app.LIMIT_BYTES - 1)),
            patch.object(app, "rate_cloud_star_only"),
            patch.object(app, "mark_one_as_listened"),
            patch.object(app, "finalize_ready_work_removals"),
            patch.object(app, "read_bearer_token", return_value="test-token"),
            patch.object(app, "save_state"),
        ]
        with ExitStack() as stack:
            for test_patch in test_patches:
                stack.enter_context(test_patch)
            result = app.process_trackwise_work(
                {"id": 654321},
                asmr="asmr",
                asmrone="asmrone",
                rpc=Mock(),
                manager_cfg={},
                target=target,
                staging=self.staging,
                state=state,
                username="user",
                api_base="https://example.invalid/api/",
            )

        self.assertTrue(result)
        self.assertEqual(len(downloads), 2)  # Each track is still individually downloaded/verified.
        self.assertEqual(len(imported_batches), 1)
        self.assertEqual([p.name for p in imported_batches[0]], ["01.m4a", "02.m4a"])
        track_rows = state["works"]["654321"]["trackwise_tracks"]
        self.assertTrue(track_rows["01.wav"]["completed"])
        self.assertTrue(track_rows["02.wav"]["completed"])
        self.assertEqual(state["works"]["654321"]["phase"], "rated")


if __name__ == "__main__":
    unittest.main()
