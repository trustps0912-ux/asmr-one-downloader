from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asmr_marked as app


class FakeRPC:
    def __init__(self, *, probe_status: str = "complete", active=None, waiting=None, stopped=None):
        self.probe_status = probe_status
        self.active = list(active or [])
        self.waiting = list(waiting or [])
        self.stopped = list(stopped or [])
        self.calls: list[tuple[str, list]] = []

    def call(self, method: str, params=None):
        params = list(params or [])
        self.calls.append((method, params))
        if method == "aria2.tellActive":
            return self.active
        if method == "aria2.tellWaiting":
            return self.waiting
        if method == "aria2.tellStopped":
            return self.stopped
        if method == "aria2.addUri":
            return "0123456789abcdef" if params[1].get("dry-run") == "true" else "fedcba9876543210"
        if method == "aria2.tellStatus":
            return {
                "gid": params[0],
                "status": self.probe_status,
                "errorCode": "0" if self.probe_status == "complete" else "22",
                "errorMessage": "HTTP 403 Forbidden" if self.probe_status == "error" else "",
            }
        if method in {"aria2.removeDownloadResult", "aria2.forceRemove"}:
            return "OK"
        raise AssertionError(f"Unexpected aria2 RPC method: {method}")


class DownloadRecoveryTests(unittest.TestCase):
    def test_aria2_task_matching_uses_exact_local_path(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "audio.wav"
            rpc = FakeRPC(active=[{
                "gid": "a" * 16,
                "status": "active",
                "files": [{"path": str(target)}],
            }])
            result = app.aria2_tasks_for_paths(rpc, [target])
            self.assertEqual(
                [task["gid"] for task in result[app.normalize_aria2_path(target)]],
                ["a" * 16],
            )

    def test_dry_run_probe_does_not_target_staging_and_cleans_probe_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp) / "state"
            rpc = FakeRPC(probe_status="complete")
            with patch.object(app, "STATE_DIR", state_dir):
                available, detail = app.aria2_probe_url(
                    rpc, "https://example.invalid/audio.wav"
                )

            self.assertTrue(available, detail)
            add_call = next(call for call in rpc.calls if call[0] == "aria2.addUri")
            options = add_call[1][1]
            self.assertEqual(options["dry-run"], "true")
            self.assertEqual(options["max-tries"], "1")
            self.assertNotEqual(Path(options["dir"]), Path(temp))
            self.assertTrue(str(Path(options["dir"])).startswith(str(state_dir)))
            probe_root = state_dir / ".aria2-probes"
            self.assertTrue(probe_root.is_dir())
            self.assertEqual(list(probe_root.iterdir()), [])

    def test_dry_run_http_error_is_not_treated_as_available(self):
        with tempfile.TemporaryDirectory() as temp:
            rpc = FakeRPC(probe_status="error")
            with patch.object(app, "STATE_DIR", Path(temp)):
                available, detail = app.aria2_probe_url(
                    rpc, "https://example.invalid/audio.wav"
                )
            self.assertFalse(available)
            self.assertIn("403", detail)

    def test_existing_active_task_prevents_duplicate_submission(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "audio.wav"
            target.write_bytes(b"partial audio")
            Path(str(target) + ".aria2").write_bytes(b"aria2 control")
            rpc = FakeRPC(active=[{
                "gid": "b" * 16,
                "status": "active",
                "files": [{"path": str(target)}],
            }])
            gid, detail = app.submit_resumed_audio(
                rpc, "https://example.invalid/audio.wav", target
            )
            self.assertIsNone(gid)
            self.assertIn("已有 aria2", detail)
            self.assertFalse(any(call[0] == "aria2.addUri" for call in rpc.calls))
            self.assertEqual(target.read_bytes(), b"partial audio")
            self.assertTrue(Path(str(target) + ".aria2").is_file())

    def test_resume_requires_always_resume_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "audio.wav"
            target.write_bytes(b"partial audio")
            sidecar = Path(str(target) + ".aria2")
            sidecar.write_bytes(b"aria2 control")
            rpc = FakeRPC()
            gid, detail = app.submit_resumed_audio(
                rpc, "https://example.invalid/audio.wav", target
            )
            self.assertEqual(gid, "fedcba9876543210", detail)
            add_call = next(call for call in rpc.calls if call[0] == "aria2.addUri")
            options = add_call[1][1]
            self.assertEqual(options["continue"], "true")
            self.assertEqual(options["always-resume"], "true")
            self.assertEqual(options["allow-overwrite"], "false")
            self.assertEqual(options["auto-file-renaming"], "false")
            self.assertEqual(target.read_bytes(), b"partial audio")
            self.assertTrue(sidecar.is_file())

    def test_signed_url_query_is_redacted_from_diagnostics(self):
        value = "request failed: https://cdn.example/audio.wav?token=secret&expires=123"
        redacted = app.redact_sensitive_urls(value)
        self.assertIn("https://cdn.example/audio.wav?<query-redacted>", redacted)
        self.assertNotIn("secret", redacted)
        self.assertNotIn("expires=123", redacted)

    def test_missing_recovery_manifest_uses_metadata_only_retries(self):
        with tempfile.TemporaryDirectory() as temp:
            stage_dir = Path(temp) / "RJ00000001"
            stage_dir.mkdir()
            selected = [{"path": "audio.wav"}]
            with (
                patch.object(app, "DOWNLOAD_RESOURCE_PROBE_ATTEMPTS", 3),
                patch.object(app, "DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS", 0),
                patch.object(
                    app,
                    "refresh_recovery_metadata",
                    side_effect=[(False, "temporary 403"), (False, "still unavailable"), (True, "updated")],
                ) as refresh,
                patch.object(app.time, "sleep") as sleep,
            ):
                app.ensure_recovery_manifest_with_retries(
                    "asmr", "RJ00000001", stage_dir, selected
                )
            self.assertEqual(refresh.call_count, 3)
            self.assertEqual(sleep.call_count, 2)

    def test_one_run_skip_is_not_persistently_filtered(self):
        items = [{"id": 1}, {"id": 2}, {"id": 3}]
        deferred = {1}
        skipped_this_run = {2}
        self.assertEqual(
            [item["id"] for item in app.filter_processable_items(items, deferred, skipped_this_run)],
            [3],
        )
        # A fresh run starts with an empty in-memory skip set and rechecks RJ 2.
        self.assertEqual(
            [item["id"] for item in app.filter_processable_items(items, deferred, set())],
            [2, 3],
        )

    def test_100_probe_exhaustion_preserves_audio_and_aria2_control_file(self):
        with tempfile.TemporaryDirectory() as temp:
            stage_dir = Path(temp) / "RJ00000001"
            stage_dir.mkdir()
            audio = stage_dir / "audio.wav"
            sidecar = Path(str(audio) + ".aria2")
            audio.write_bytes(b"already downloaded bytes")
            sidecar.write_bytes(b"aria2 control data")
            (stage_dir / ".recover").write_text(
                json.dumps([{
                    "path": "audio.wav",
                    "url": "https://example.invalid/audio.wav",
                    "should_download": True,
                    "fileId": 123,
                }]),
                encoding="utf-8",
            )
            selected = [{"path": "audio.wav", "fileId": 123}]
            rpc = FakeRPC()

            with (
                patch.object(app, "DOWNLOAD_RESOURCE_PROBE_ATTEMPTS", 2),
                patch.object(app, "DOWNLOAD_RESOURCE_PROBE_INTERVAL_SECONDS", 0),
                patch.object(app, "check_with_asmr", return_value=(
                    False, "Aria2 control file found", "aria2 control file found", 0
                )),
                patch.object(app, "refresh_recovery_metadata", return_value=(True, "refreshed")),
                patch.object(
                    app,
                    "aria2_tasks_for_paths",
                    side_effect=lambda _rpc, paths: {
                        app.normalize_aria2_path(path): [] for path in paths
                    },
                ),
                patch.object(app, "aria2_probe_url", return_value=(False, "HTTP 403 Forbidden")) as probe,
                patch.object(app.time, "sleep"),
            ):
                with self.assertRaises(app.WorkSkippedForRun) as caught:
                    app.verify_with_recovery(
                        "asmr", "RJ00000001", stage_dir, selected, rpc
                    )

            self.assertEqual(caught.exception.attempts, 2)
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(audio.read_bytes(), b"already downloaded bytes")
            self.assertEqual(sidecar.read_bytes(), b"aria2 control data")


    def test_start_aria2_reuses_existing_local_rpc_service(self):
        rpc = Mock()
        rpc.call.return_value = {"version": "1.38.0"}

        with (
            patch.object(app, "Aria2RPC", return_value=rpc) as rpc_factory,
            patch.object(app.subprocess, "Popen") as popen,
        ):
            actual_rpc, process, conf_path = app.start_aria2(
                "/usr/bin/aria2c",
                {"host": "http://localhost", "port": 6800, "secret": "test-secret"},
            )

        self.assertIs(actual_rpc, rpc)
        self.assertIsNone(process)
        self.assertIsNone(conf_path)
        rpc_factory.assert_called_once_with("http://localhost:6800", "test-secret")
        rpc.call.assert_called_once_with("aria2.getVersion")
        popen.assert_not_called()

    def test_start_aria2_launches_local_process_when_rpc_is_unavailable(self):
        rpc = Mock()
        rpc.call.side_effect = [
            RuntimeError("RPC is not responding"),
            {"version": "1.38.0"},
        ]
        process = Mock()
        process.poll.return_value = None

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state_dir = root / "state"
            log_file = root / "logs" / "automation.log"
            log_file.parent.mkdir(parents=True)

            with (
                patch.object(app, "STATE_DIR", state_dir),
                patch.object(app, "LOG_FILE", log_file),
                patch.object(app, "Aria2RPC", return_value=rpc),
                patch.object(app.subprocess, "Popen", return_value=process) as popen,
                patch.object(app.time, "sleep") as sleep,
            ):
                actual_rpc, actual_process, conf_path = app.start_aria2(
                    "/usr/bin/aria2c",
                    {"host": "http://127.0.0.1", "port": 6801, "secret": "test-secret"},
                )

            self.assertIs(actual_rpc, rpc)
            self.assertIs(actual_process, process)
            self.assertEqual(conf_path, state_dir / "aria2-automation.conf")
            self.assertTrue(conf_path.is_file())
            self.assertEqual(conf_path.stat().st_mode & 0o777, 0o600)
            config_text = conf_path.read_text(encoding="utf-8")
            self.assertIn("enable-rpc=true", config_text)
            self.assertIn("rpc-listen-port=6801", config_text)
            self.assertIn("rpc-secret=test-secret", config_text)
            popen.assert_called_once()
            self.assertEqual(popen.call_args.args[0][0], "/usr/bin/aria2c")
            sleep.assert_not_called()


    def _make_music_import_file(self, root: Path, name: str) -> Path:
        path = root / "RJ271052" / "wav" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"sample audio bytes")
        return path

    def test_music_import_retries_connection_and_visibility_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = self._make_music_import_file(root, "001第三階層冒険者.m4a")
            key = str(path.resolve())
            output = f"{key}\tMUSICPID0001\tunknown"
            run_script = Mock(side_effect=[
                RuntimeError("execution error: Music connection is invalid (-609)"),
                RuntimeError("Music did not expose exactly one track at the original path (-2700)"),
                output,
            ])
            manifest = {}
            state = {"works": {}}

            with (
                patch.object(app, "TARGET_EXPECTED", root),
                patch.object(app, "run_osascript", run_script),
                patch.object(app, "query_matching_shared_tracks", return_value=[]),
                patch.object(app, "query_tracks_by_location", return_value={key: []}) as lookup,
                patch.object(app, "MUSIC_IMPORT_MAX_ATTEMPTS", 3),
                patch.object(app, "MUSIC_IMPORT_RETRY_DELAYS_SECONDS", (0, 0)),
                patch.object(app, "MUSIC_IMPORT_RECONCILE_ATTEMPTS", 1),
                patch.object(app.time, "sleep") as sleep,
                patch.object(app, "atomic_write_json") as write_manifest,
                patch.object(app, "save_state") as write_state,
            ):
                app.import_files_into_music([path], manifest, state)

            self.assertEqual(run_script.call_count, 3)
            self.assertEqual(lookup.call_count, 2)
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(manifest[key]["persistent_id"], "MUSICPID0001")
            write_manifest.assert_called_once()
            write_state.assert_called_once()
            self.assertEqual(run_script.call_args_list[0].args[1], [key])

    def test_music_import_saves_each_receipt_and_defers_failed_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = self._make_music_import_file(root, "001-first.m4a")
            second = self._make_music_import_file(root, "002-second.m4a")
            first_key = str(first.resolve())
            second_key = str(second.resolve())

            def run_for_path(_script, paths, *_args, **_kwargs):
                self.assertEqual(len(paths), 1)
                key = paths[0]
                if key == first_key:
                    return f"{key}\tMUSICPID0001\tuploaded"
                raise RuntimeError("Music connection is invalid (-609)")

            run_script = Mock(side_effect=run_for_path)
            manifest = {}
            state = {"works": {}}

            with (
                patch.object(app, "TARGET_EXPECTED", root),
                patch.object(app, "run_osascript", run_script),
                patch.object(app, "query_matching_shared_tracks", return_value=[]),
                patch.object(app, "query_tracks_by_location", return_value={first_key: [], second_key: []}),
                patch.object(app, "MUSIC_IMPORT_MAX_ATTEMPTS", 2),
                patch.object(app, "MUSIC_IMPORT_RETRY_DELAYS_SECONDS", (0,)),
                patch.object(app, "MUSIC_IMPORT_RECONCILE_ATTEMPTS", 1),
                patch.object(app.time, "sleep"),
                patch.object(app, "atomic_write_json") as write_manifest,
                patch.object(app, "save_state") as write_state,
            ):
                app.import_files_into_music([first, second], manifest, state)

            self.assertIn(first_key, manifest)
            self.assertEqual(manifest[first_key]["persistent_id"], "MUSICPID0001")
            self.assertIn(second_key, manifest)
            self.assertTrue(manifest[second_key]["deferred_import_failure"])
            self.assertTrue(manifest[second_key]["deferred_import_retry_pending"])
            self.assertIsNone(manifest[second_key]["persistent_id"])
            self.assertTrue(second.is_file())
            self.assertEqual(write_manifest.call_count, 2)
            self.assertEqual(write_state.call_count, 2)
            self.assertEqual(run_script.call_count, 3)

    def test_music_import_recovers_a_uniquely_relocated_track_without_adding_again(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = self._make_music_import_file(root, "001-copied-into-media.m4a")
            key = str(path.resolve())
            run_script = Mock(side_effect=RuntimeError(
                "Music did not expose exactly one track at the original path (-2700)"
            ))
            manifest = {}
            state = {"works": {}}

            with (
                patch.object(app, "TARGET_EXPECTED", root),
                patch.object(app, "run_osascript", run_script),
                patch.object(app, "query_matching_shared_tracks", return_value=[]),
                patch.object(
                    app, "query_tracks_by_location",
                    return_value={key: [("MUSICPID-COPIED", "uploaded")]},
                ) as lookup,
                patch.object(app, "MUSIC_IMPORT_RECONCILE_ATTEMPTS", 1),
                patch.object(app, "atomic_write_json"),
                patch.object(app, "save_state"),
            ):
                app.import_files_into_music([path], manifest, state)

            self.assertEqual(run_script.call_count, 1)
            lookup.assert_called_once_with([key])
            self.assertEqual(manifest[key]["persistent_id"], "MUSICPID-COPIED")

    def test_music_import_quarantines_ambiguous_metadata_match_and_continues_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = self._make_music_import_file(root, "001-ambiguous.m4a")
            key = str(path.resolve())
            run_script = Mock(side_effect=RuntimeError("Music add result uncertain"))
            manifest = {}
            state = {"works": {}}

            with (
                patch.object(app, "TARGET_EXPECTED", root),
                patch.object(app, "run_osascript", run_script),
                patch.object(app, "query_matching_shared_tracks", return_value=[]),
                patch.object(
                    app, "query_tracks_by_location",
                    return_value={key: [("", "metadata-ambiguous:2")]},
                ),
                patch.object(app, "MUSIC_IMPORT_RECONCILE_ATTEMPTS", 1),
                patch.object(app, "atomic_write_json"),
                patch.object(app, "save_state"),
            ):
                app.import_files_into_music([path], manifest, state)

            self.assertEqual(run_script.call_count, 1)
            self.assertIn(key, manifest)
            self.assertTrue(manifest[key]["manual_review_required"])
            self.assertTrue(manifest[key]["retry_exhausted"])
            self.assertTrue(path.is_file())

    def test_import_applescript_checks_existing_track_and_polls_before_failing(self):
        script = app.IMPORT_APPLESCRIPT
        self.assertLess(script.index("existingTracks"), script.index("add thisAlias"))
        self.assertIn("repeat with verifyAttempt from 1 to 40", script)
        self.assertIn("delay 0.5", script)
        self.assertIn("after 20 seconds", script)
        self.assertIn("Multiple Music tracks have the exact source path", script)
        self.assertIn("candidatePath is onePath", script)


if __name__ == "__main__":
    unittest.main()
