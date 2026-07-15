#!/usr/bin/env python3
"""Tests d'intégration du dédupliqueur APFS.

Définir APFS_DEDUPE_TEST_ROOT pour forcer les fixtures sur un volume APFS
jetable. Définir APFS_DEDUPE_DOCKER_IMAGE pour rendre le test Docker obligatoire.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
import apfs_dedupe as app  # noqa: E402


def write_independent(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def without_provenance(snapshot: app.MetadataSnapshot) -> app.MetadataSnapshot:
    return replace(
        snapshot,
        xattrs=tuple(item for item in snapshot.xattrs if item[0] != app.PROVENANCE_XATTR),
    )


def with_xattr(snapshot: app.MetadataSnapshot, name: str, value: str) -> app.MetadataSnapshot:
    xattrs = {attribute_name: attribute_value for attribute_name, attribute_value in snapshot.xattrs}
    xattrs[name] = value
    return replace(snapshot, xattrs=tuple(sorted(xattrs.items())))


def copy_tree_by_bytes(source: Path, destination: Path) -> list[Path]:
    """Copie une petite arborescence sans cp/copyfile, donc sans clone implicite."""
    copied: list[Path] = []
    pending = [source]
    while pending:
        directory = pending.pop()
        relative_directory = directory.relative_to(source)
        (destination / relative_directory).mkdir(parents=True, exist_ok=True)
        for entry in os.scandir(directory):
            if entry.name == ".git":
                continue
            path = Path(entry.path)
            relative_path = path.relative_to(source)
            file_stat = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(file_stat.st_mode):
                continue
            if stat.S_ISDIR(file_stat.st_mode):
                pending.append(path)
                continue
            if not stat.S_ISREG(file_stat.st_mode):
                continue
            target = destination / relative_path
            with path.open("rb") as source_handle, target.open("xb") as target_handle:
                shutil.copyfileobj(source_handle, target_handle, length=1024 * 1024)
                target_handle.flush()
                os.fsync(target_handle.fileno())
            target.chmod(stat.S_IMODE(file_stat.st_mode))
            copied.append(relative_path)
    return copied


class APFSDedupeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.maxDiff = None
        if sys.platform != "darwin":
            self.skipTest("Tests réservés à macOS")
        configured_root = os.environ.get("APFS_DEDUPE_TEST_ROOT")
        self.temporary_parent: tempfile.TemporaryDirectory[str] | None = None
        if configured_root:
            root = Path(configured_root)
            root.mkdir(parents=True, exist_ok=True)
        else:
            self.temporary_parent = tempfile.TemporaryDirectory(prefix="apfs-dedupe-tests-")
            root = Path(self.temporary_parent.name)
        self.root = root / f"case-{uuid.uuid4().hex}"
        self.root.mkdir()
        self.state = self.root / "state"

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        if self.temporary_parent is not None:
            self.temporary_parent.cleanup()

    def records_for_pair(self, source: Path, target: Path) -> tuple[app.FileRecord, app.FileRecord]:
        return self.records_for_pair_at(self.root, self.state, source, target)

    def records_for_pair_at(
        self,
        root: Path,
        state: Path,
        source: Path,
        target: Path,
    ) -> tuple[app.FileRecord, app.FileRecord]:
        result = app.scan([root], state, 1)
        self.assertFalse(result.errors, result.errors)
        for group in result.groups:
            paths = {record.path for record in group}
            if source in paths and target in paths:
                by_path = {record.path: record for record in group}
                return by_path[source], by_path[target]
        self.fail("La paire de doublons attendue n'a pas été trouvée")

    def replace(self, source: Path, target: Path) -> bool:
        return self.replace_at(self.root, self.state, source, target)

    def replace_at(self, root: Path, state: Path, source: Path, target: Path) -> bool:
        state.mkdir(mode=0o700, exist_ok=True)
        journal = app.Journal(state / f"test-{uuid.uuid4().hex}.jsonl")
        try:
            source_record, target_record = self.records_for_pair_at(root, state, source, target)
            return app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

    def recover(self) -> tuple[int, dict[str, object]]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = app.run_recover([self.root], self.state)
        return result, json.loads(output.getvalue())

    def metadata_with_simulated_added_provenance(self, source: Path, target: Path):
        """Simule l'ajout système sans tenter d'écrire un xattr protégé."""
        source_clone_id = app.clone_id(source)
        target_clone_id = app.clone_id(target)
        self.assertIsNotNone(source_clone_id)
        self.assertNotEqual(source_clone_id, target_clone_id)
        real_metadata_snapshot = app.metadata_snapshot

        def snapshot(path: Path) -> app.MetadataSnapshot:
            current = without_provenance(real_metadata_snapshot(path))
            if path != source and app.clone_id(path) == source_clone_id:
                return with_xattr(current, app.PROVENANCE_XATTR, "simulated-system-value")
            return current

        return snapshot

    def test_clone_is_not_a_hard_link_and_writes_are_private(self) -> None:
        original = b"A" * (2 * 1024 * 1024) + b"middle" + b"Z" * (2 * 1024 * 1024)
        source = self.root / "backup" / "asset.bin"
        target = self.root / "work" / "asset.bin"
        write_independent(source, original)
        write_independent(target, original)

        self.assertTrue(self.replace(source, target))
        self.assertNotEqual(source.lstat().st_ino, target.lstat().st_ino)
        self.assertEqual(source.lstat().st_nlink, 1)
        self.assertEqual(target.lstat().st_nlink, 1)
        self.assertIsNotNone(app.clone_id(source))
        self.assertEqual(app.clone_id(source), app.clone_id(target))
        self.assertTrue(app.extended_flags(source) & app.EF_MAY_SHARE_BLOCKS)
        self.assertTrue(app.extended_flags(target) & app.EF_SHARES_ALL_BLOCKS)

        with target.open("r+b") as handle:
            handle.seek(1024 * 1024)
            handle.write(b"WORK")
        self.assertEqual(source.read_bytes(), original)
        target_after_work_edit = target.read_bytes()

        with source.open("r+b") as handle:
            handle.seek(0)
            handle.write(b"BACKUP")
        self.assertEqual(target.read_bytes(), target_after_work_edit)

        target.unlink()
        self.assertTrue(source.exists())
        self.assertEqual(source.read_bytes()[:6], b"BACKUP")

    def test_long_target_name_does_not_cause_errno_63(self) -> None:
        """Regression : un nom cible à la limite NAME_MAX ne doit pas produire
        un nom temporaire trop long (Errno 63)."""
        name_max = os.pathconf(self.root, "PC_NAME_MAX")
        content = b"long-name-regression" * 65536
        source = self.root / "source.bin"
        target_name = "a" * name_max
        target = self.root / target_name
        write_independent(source, content)
        write_independent(target, content)

        self.assertTrue(self.replace(source, target))
        self.assertEqual(source.read_bytes(), target.read_bytes())
        self.assertEqual(app.clone_id(source), app.clone_id(target))
        self.assertTrue(app.extended_flags(target) & app.EF_SHARES_ALL_BLOCKS)
        temp_files = list(target.parent.glob(f"*{app.TEMP_MARKER}*.tmp"))
        self.assertEqual(len(temp_files), 0)

    def test_target_metadata_is_preserved(self) -> None:
        content = b"metadata-preservation" * 8192
        source = self.root / "source.bin"
        target = self.root / "target.bin"
        write_independent(source, content)
        write_independent(target, content)
        source.chmod(0o600)
        target.chmod(0o640)
        timestamp_ns = 1_700_000_000_123_456_789
        os.utime(target, ns=(timestamp_ns, timestamp_ns))
        app.set_xattr(target, "com.example.apfs-dedupe-test", b"destination-only-metadata")
        acl_result = subprocess.run(
            ["/bin/chmod", "+a", "everyone allow read", str(target)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        before = app.metadata_snapshot(target)

        self.assertTrue(self.replace(source, target))
        self.assertEqual(app.metadata_snapshot(target), before)
        self.assertEqual(app.get_xattr(target, "com.example.apfs-dedupe-test"), b"destination-only-metadata")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        if acl_result.returncode == 0:
            self.assertTrue(before.acl_and_flags_listing)

    def test_target_access_time_is_preserved_after_verification(self) -> None:
        source = self.root / "source-directory" / "asset.bin"
        target = self.root / "target-directory" / "asset.bin"
        content = b"access-time-preservation" * 8192
        write_independent(source, content)
        write_independent(target, content)

        result = app.scan([self.root], self.state, 1)
        by_path = {record.path: record for group in result.groups for record in group}
        expected = app.metadata_snapshot(target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "access-time.jsonl")
        try:
            self.assertTrue(app.replace_with_verified_clone(by_path[source], by_path[target], journal))
        finally:
            journal.close()

        self.assertEqual(app.metadata_snapshot(target), expected)

    def test_added_provenance_is_allowed_for_an_ordinary_transaction(self) -> None:
        source = self.root / "source.js"
        target = self.root / "target.php"
        content = b"ordinary source dependency" * 8192
        write_independent(source, content)
        write_independent(target, content)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "ordinary-provenance.jsonl")
        simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
        try:
            with mock.patch.object(app, "metadata_snapshot", side_effect=simulated_snapshot):
                self.assertTrue(app.replace_with_verified_clone(source_record, target_record, journal))
        finally:
            journal.close()

        self.assertEqual(source.read_bytes(), content)
        self.assertEqual(target.read_bytes(), content)
        self.assertEqual(app.clone_id(source), app.clone_id(target))

    def test_added_provenance_rolls_back_cleanly_after_swap(self) -> None:
        source = self.root / "source.js"
        target = self.root / "target.php"
        content = b"ordinary rollback" * 8192
        write_independent(source, content)
        write_independent(target, content)
        original_inode = target.lstat().st_ino
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "ordinary-provenance-rollback.jsonl")
        simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
        try:
            with mock.patch.object(app, "metadata_snapshot", side_effect=simulated_snapshot):
                with self.assertRaisesRegex(RuntimeError, "fault"):
                    app.replace_with_verified_clone(
                        source_record,
                        target_record,
                        journal,
                        after_swap=lambda: (_ for _ in ()).throw(RuntimeError("fault after swap")),
                    )
        finally:
            journal.close()

        self.assertEqual(target.lstat().st_ino, original_inode)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))

    def test_provenance_added_after_preparation_forces_a_rollback(self) -> None:
        source = self.root / "source.js"
        target = self.root / "target.php"
        content = b"late provenance" * 8192
        write_independent(source, content)
        write_independent(target, content)
        original_inode = target.lstat().st_ino
        source_record, target_record = self.records_for_pair(source, target)
        source_clone_id = app.clone_id(source)
        real_metadata_snapshot = app.metadata_snapshot

        def delayed_provenance(path: Path) -> app.MetadataSnapshot:
            current = without_provenance(real_metadata_snapshot(path))
            if path == target and app.clone_id(path) == source_clone_id:
                return with_xattr(current, app.PROVENANCE_XATTR, "late-system-value")
            return current

        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "late-provenance-rollback.jsonl")
        try:
            with mock.patch.object(app, "metadata_snapshot", side_effect=delayed_provenance):
                with self.assertRaisesRegex(app.DedupeError, "added after preparation"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        self.assertEqual(target.lstat().st_ino, original_inode)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))

    def test_added_provenance_is_refused_for_executable_source_or_target(self) -> None:
        for source_mode, target_mode in ((0o755, 0o644), (0o644, 0o755)):
            with self.subTest(source_mode=oct(source_mode), target_mode=oct(target_mode)):
                case_root = self.root / f"case-{source_mode}-{target_mode}"
                source = case_root / "source.txt"
                target = case_root / "target.txt"
                content = b"protected provenance refusal" * 4096
                write_independent(source, content)
                write_independent(target, content)
                source.chmod(source_mode)
                target.chmod(target_mode)
                original_inode = target.lstat().st_ino
                state = case_root / "state"
                source_record, target_record = self.records_for_pair_at(case_root, state, source, target)
                state.mkdir(mode=0o700)
                journal = app.Journal(state / "protected-provenance.jsonl")
                simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
                try:
                    with mock.patch.object(app, "metadata_snapshot", side_effect=simulated_snapshot):
                        with self.assertRaises(app.ProvenancePreflightError):
                            app.replace_with_verified_clone(source_record, target_record, journal)
                finally:
                    journal.close()

                self.assertEqual(target.lstat().st_ino, original_inode)
                self.assertEqual(target.read_bytes(), content)
                self.assertFalse(list(case_root.glob(f".*{app.TEMP_MARKER}*.tmp")))

    def test_source_path_replacement_after_clone_refuses_provenance_tolerance(self) -> None:
        source = self.root / "source.txt"
        target = self.root / "target.txt"
        content = b"source identity anchoring" * 4096
        write_independent(source, content)
        write_independent(target, content)
        source.chmod(0o755)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "source-replacement.jsonl")
        simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
        real_copy_target_metadata = app.copy_target_metadata

        def replace_source_after_clone(original_target: Path, temporary: Path) -> None:
            real_copy_target_metadata(original_target, temporary)
            replacement = self.root / "replacement-source.txt"
            write_independent(replacement, content)
            replacement.chmod(0o644)
            os.replace(replacement, source)

        try:
            with mock.patch.object(
                app, "metadata_snapshot", side_effect=simulated_snapshot
            ), mock.patch.object(
                app, "copy_target_metadata", side_effect=replace_source_after_clone
            ), mock.patch.object(app, "run_lsof", side_effect=AssertionError):
                with self.assertRaisesRegex(app.DedupeError, "Source changed before com.apple.provenance"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        self.assertEqual(stat.S_IMODE(source.lstat().st_mode), 0o644)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))
        events = [
            json.loads(line)["event"]
            for line in journal.path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertNotIn("prepared", events)
        self.assertNotIn("swapped", events)

    def test_parent_move_into_app_before_swap_fails_closed(self) -> None:
        source = self.root / "source.js"
        parent = self.root / "work"
        moved_parent = self.root / "Moved.app"
        target = parent / "target.js"
        content = b"parent identity anchoring" * 4096
        write_independent(source, content)
        write_independent(target, content)
        original_inode = target.lstat().st_ino
        source_record, target_record = self.records_for_pair(source, target)
        original_metadata = app.metadata_snapshot(target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "parent-move-before-swap.jsonl")
        simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
        real_append = journal.append
        parent_moved = False

        def move_parent_after_preparation(event: str, **fields: object) -> None:
            nonlocal parent_moved
            real_append(event, **fields)
            if event == "prepared" and not parent_moved:
                parent.rename(moved_parent)
                parent.mkdir()
                write_independent(parent / "sentinel", b"do not touch")
                parent_moved = True

        try:
            with mock.patch.object(
                app, "metadata_snapshot", side_effect=simulated_snapshot
            ), mock.patch.object(
                journal, "append", side_effect=move_parent_after_preparation
            ), mock.patch.object(
                app, "rename_swap", wraps=app.rename_swap
            ) as swap:
                with self.assertRaisesRegex(app.DedupeError, "Parent folder"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
                swap.assert_not_called()
        finally:
            journal.close()

        moved_target = moved_parent / target.name
        self.assertEqual(moved_target.lstat().st_ino, original_inode)
        self.assertEqual(moved_target.read_bytes(), content)
        self.assertEqual(app.metadata_snapshot(moved_target), original_metadata)
        self.assertEqual((parent / "sentinel").read_bytes(), b"do not touch")
        self.assertFalse((parent / target.name).exists())
        self.assertFalse(list(moved_parent.glob(f".*{app.TEMP_MARKER}*.tmp")))
        self.assertFalse(list(parent.glob(f".*{app.TEMP_MARKER}*.tmp")))
        events = [
            json.loads(line)["event"]
            for line in journal.path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertNotIn("swapped", events)
        self.assertNotIn("completed", events)

    def test_added_provenance_is_refused_transactionally_for_protected_file_kinds(self) -> None:
        cases = (
            ("shebang", "source.txt", "target.txt", b"#!/bin/sh\necho protected\n"),
            ("macho", "source.txt", "target.txt", bytes.fromhex("feedfacf00000000")),
            ("app", "Example.app/Contents/Resources/source.txt", "target.txt", b"ordinary bytes"),
            ("dylib", "source.txt", "library.dylib", b"ordinary bytes"),
            ("so", "source.txt", "library.so.1", b"ordinary bytes"),
            ("bundle", "Example.bundle/Contents/Resources/source.txt", "target.txt", b"ordinary bytes"),
            (
                "framework",
                "Example.framework/Versions/A/Resources/source.txt",
                "target.txt",
                b"ordinary bytes",
            ),
            ("node", "source.txt", "addon.node", b"ordinary bytes"),
        )
        for case_name, source_name, target_name, content in cases:
            with self.subTest(case=case_name):
                case_root = self.root / f"protected-kind-{case_name}"
                source = case_root / source_name
                target = case_root / target_name
                write_independent(source, content)
                write_independent(target, content)
                original_inode = target.lstat().st_ino
                state = case_root / "state"
                source_record, target_record = self.records_for_pair_at(case_root, state, source, target)
                state.mkdir(mode=0o700)
                journal = app.Journal(state / "protected-kind.jsonl")
                simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
                try:
                    with mock.patch.object(
                        app, "metadata_snapshot", side_effect=simulated_snapshot
                    ), mock.patch.object(app, "run_lsof", side_effect=AssertionError):
                        with self.assertRaises(app.ProvenancePreflightError):
                            app.replace_with_verified_clone(source_record, target_record, journal)
                finally:
                    journal.close()

                self.assertEqual(target.lstat().st_ino, original_inode)
                self.assertEqual(target.read_bytes(), content)
                self.assertFalse(list(case_root.glob(f".*{app.TEMP_MARKER}*.tmp")))
                events = [
                    json.loads(line)["event"]
                    for line in journal.path.read_text(encoding="utf-8").splitlines()
                ]
                self.assertNotIn("prepared", events)
                self.assertNotIn("swapped", events)

    def test_metadata_refusal_happens_before_lsof_and_temporary_rehash(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        content = b"metadata-refusal" * 8192
        write_independent(source, content)
        write_independent(target, content)
        source.chmod(0o755)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "metadata-refusal.jsonl")
        real_digest = app.stable_digest
        hashed_paths: list[Path] = []
        simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)

        def track_digest(path: Path) -> tuple[str, app.FileIdentity]:
            hashed_paths.append(path)
            return real_digest(path)

        try:
            with mock.patch.object(app, "stable_digest", side_effect=track_digest), mock.patch.object(
                app, "metadata_snapshot", side_effect=simulated_snapshot
            ), mock.patch.object(app, "run_lsof", side_effect=AssertionError):
                with self.assertRaisesRegex(
                    app.ProvenancePreflightError, "Target metadata could not be preserved"
                ):
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        self.assertFalse(any(app.TEMP_MARKER in path.name for path in hashed_paths))
        self.assertEqual(source.read_bytes(), content)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))
        events = [
            json.loads(line)["event"]
            for line in (self.state / "metadata-refusal.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertNotIn("prepared", events)
        self.assertNotIn("swapped", events)

    def test_provenance_tolerance_accepts_ordinary_sources_and_targets(self) -> None:
        paths = (
            self.root / "source.js",
            self.root / "target.php",
            self.root / "image.png",
            self.root / "notes.txt",
        )
        for path, content in zip(paths, (b"console.log('safe');", b"<?php echo 'safe';", b"\x89PNG\r\n\x1a\n", b"plain text")):
            write_independent(path, content)
            self.assertIsNone(app.executable_risk_reason(path))
        self.assertIsNone(app.provenance_tolerance_reason(paths[0], paths[1]))

    def test_provenance_tolerance_refuses_executables_scripts_and_native_headers(self) -> None:
        cases = (
            ("executable.txt", b"ordinary text", 0o755, "executable bit"),
            ("script.txt", b"#!/bin/sh\necho unsafe\n", 0o644, "shebang"),
            ("script-executable.txt", b"#!/bin/sh\necho unsafe\n", 0o755, "executable bit"),
            ("elf.txt", b"\x7fELF\x02\x01\x01\x00", 0o644, "ELF header"),
            ("pe.txt", b"MZ\x90\x00\x03\x00\x00\x00", 0o644, "DOS/PE header"),
            ("archive.txt", b"!<arch>\n", 0o644, "native library archive"),
        )
        for name, content, mode, expected_reason in cases:
            path = self.root / name
            write_independent(path, content)
            path.chmod(mode)
            self.assertEqual(app.executable_risk_reason(path), expected_reason)
        for index, magic in enumerate(
            (
                "feedface",
                "cefaedfe",
                "feedfacf",
                "cffaedfe",
                "cafebabe",
                "bebafeca",
                "cafebabf",
                "bfbafeca",
            )
        ):
            path = self.root / f"macho-{index}.txt"
            write_independent(path, bytes.fromhex(magic) + b"\0" * 4)
            self.assertEqual(app.executable_risk_reason(path), "Mach-O header")

    def test_provenance_tolerance_refuses_code_bundles_and_native_library_names(self) -> None:
        paths = (
            self.root / "Example.app" / "Contents" / "Resources" / "readme.js",
            self.root / "Example.framework" / "Versions" / "A" / "Headers" / "readme.txt",
            self.root / "Example.bundle" / "Contents" / "Resources" / "readme.txt",
            self.root / "library.dylib",
            self.root / "library.dylib.1",
            self.root / "library.so",
            self.root / "library.so.1",
            self.root / "addon.node",
            self.root / "library.a",
            self.root / "library.dll",
        )
        for path in paths:
            write_independent(path, b"ordinary bytes")
            self.assertIsNotNone(app.executable_risk_reason(path), path)

    def test_provenance_tolerance_refuses_code_signing_xattrs(self) -> None:
        path = self.root / "signed-text.txt"
        write_independent(path, b"ordinary text")
        with mock.patch.object(app, "list_xattrs", return_value=["com.apple.cs.CodeDirectory"]):
            self.assertEqual(app.executable_risk_reason(path), "code-signing xattr")

    def test_only_added_provenance_is_the_unique_metadata_exception(self) -> None:
        path = self.root / "ordinary.txt"
        write_independent(path, b"ordinary metadata")
        expected = without_provenance(app.metadata_snapshot(path))
        added_provenance = with_xattr(expected, app.PROVENANCE_XATTR, "new")

        self.assertTrue(app.has_only_added_provenance_xattr(expected, added_provenance))
        self.assertFalse(app.has_only_added_provenance_xattr(added_provenance, expected))
        self.assertFalse(
            app.has_only_added_provenance_xattr(
                with_xattr(expected, app.PROVENANCE_XATTR, "old"),
                added_provenance,
            )
        )

    def test_quarantine_acl_permissions_and_other_xattrs_are_not_tolerated(self) -> None:
        source = self.root / "source.txt"
        target = self.root / "target.txt"
        write_independent(source, b"ordinary metadata refusal")
        write_independent(target, b"ordinary metadata refusal")
        source_record, target_record = self.records_for_pair(source, target)
        expected = without_provenance(app.metadata_snapshot(target))
        added_provenance = with_xattr(expected, app.PROVENANCE_XATTR, "new")
        expected_with_quarantine = with_xattr(expected, "com.apple.quarantine", "before")
        cases = (
            (expected, with_xattr(added_provenance, "com.apple.quarantine", "added")),
            (
                expected_with_quarantine,
                with_xattr(
                    with_xattr(expected_with_quarantine, app.PROVENANCE_XATTR, "new"),
                    "com.apple.quarantine",
                    "after",
                ),
            ),
            (expected, replace(added_provenance, acl_and_flags_listing="unexpected ACL")),
            (expected, replace(added_provenance, mode=expected.mode ^ 0o100)),
            (expected, with_xattr(added_provenance, "com.example.other", "changed")),
        )
        for expected_snapshot, actual_snapshot in cases:
            with mock.patch.object(app, "metadata_snapshot", return_value=actual_snapshot):
                with self.assertRaises(app.MetadataMismatchError):
                    app.assert_metadata_matches_or_added_provenance(
                        target,
                        expected_snapshot,
                        source_record,
                        target_record,
                    )

    def test_provenance_tolerance_never_relaxes_other_metadata_transactionally(self) -> None:
        cases = (
            (
                "quarantine-added",
                lambda snapshot: snapshot,
                lambda snapshot: with_xattr(
                    with_xattr(snapshot, app.PROVENANCE_XATTR, "new"),
                    "com.apple.quarantine",
                    "added",
                ),
            ),
            (
                "quarantine-changed",
                lambda snapshot: with_xattr(snapshot, "com.apple.quarantine", "before"),
                lambda snapshot: with_xattr(
                    with_xattr(snapshot, app.PROVENANCE_XATTR, "new"),
                    "com.apple.quarantine",
                    "after",
                ),
            ),
            (
                "acl",
                lambda snapshot: snapshot,
                lambda snapshot: replace(
                    with_xattr(snapshot, app.PROVENANCE_XATTR, "new"),
                    acl_and_flags_listing=f"{snapshot.acl_and_flags_listing}\nunexpected ACL",
                ),
            ),
            (
                "permissions",
                lambda snapshot: snapshot,
                lambda snapshot: replace(
                    with_xattr(snapshot, app.PROVENANCE_XATTR, "new"),
                    mode=snapshot.mode ^ 0o100,
                ),
            ),
            (
                "provenance-changed",
                lambda snapshot: with_xattr(snapshot, app.PROVENANCE_XATTR, "before"),
                lambda snapshot: with_xattr(snapshot, app.PROVENANCE_XATTR, "after"),
            ),
            (
                "provenance-removed",
                lambda snapshot: with_xattr(snapshot, app.PROVENANCE_XATTR, "before"),
                lambda snapshot: snapshot,
            ),
        )
        for case_name, expected_transform, actual_transform in cases:
            with self.subTest(case=case_name):
                case_root = self.root / f"metadata-{case_name}"
                source = case_root / "source.txt"
                target = case_root / "target.txt"
                content = b"strict metadata transaction" * 4096
                write_independent(source, content)
                write_independent(target, content)
                original_inode = target.lstat().st_ino
                state = case_root / "state"
                source_record, target_record = self.records_for_pair_at(case_root, state, source, target)
                source_clone_id = app.clone_id(source)
                self.assertIsNotNone(source_clone_id)
                real_metadata_snapshot = app.metadata_snapshot

                def simulated_snapshot(path: Path) -> app.MetadataSnapshot:
                    current = without_provenance(real_metadata_snapshot(path))
                    if path == target:
                        return expected_transform(current)
                    if path != source and app.clone_id(path) == source_clone_id:
                        return actual_transform(current)
                    return current

                state.mkdir(mode=0o700)
                journal = app.Journal(state / "strict-metadata.jsonl")
                try:
                    with mock.patch.object(
                        app, "metadata_snapshot", side_effect=simulated_snapshot
                    ), mock.patch.object(app, "run_lsof", side_effect=AssertionError):
                        with self.assertRaises(app.MetadataMismatchError):
                            app.replace_with_verified_clone(source_record, target_record, journal)
                finally:
                    journal.close()

                self.assertEqual(target.lstat().st_ino, original_inode)
                self.assertEqual(target.read_bytes(), content)
                self.assertFalse(list(case_root.glob(f".*{app.TEMP_MARKER}*.tmp")))
                events = [
                    json.loads(line)["event"]
                    for line in journal.path.read_text(encoding="utf-8").splitlines()
                ]
                self.assertNotIn("prepared", events)
                self.assertNotIn("swapped", events)

    def test_run_lsof_checks_several_paths_in_one_process(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"source")
        write_independent(target, b"target")
        result = subprocess.CompletedProcess([], 0, stdout="p4242\n", stderr="")

        with mock.patch.object(app.subprocess, "run", return_value=result) as run:
            self.assertEqual(app.run_lsof(source, target), {4242})

        self.assertEqual(
            run.call_args.args[0],
            [str(shutil.which("lsof") or "/usr/sbin/lsof"), "-Fp", "--", str(source), str(target)],
        )

    def test_run_lsof_reports_all_requested_paths_on_failure(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        result = subprocess.CompletedProcess([], 2, stdout="", stderr="simulated lsof failure")

        with mock.patch.object(app.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(app.DedupeError, f"{source}.*{target}.*simulated lsof failure"):
                app.run_lsof(source, target)

    def test_successful_clone_combines_initial_lsof_paths(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        content = b"combined-lsof" * 8192
        write_independent(source, content)
        write_independent(target, content)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "combined-lsof.jsonl")
        try:
            with mock.patch.object(app, "run_lsof", return_value=set()) as run_lsof:
                self.assertTrue(app.replace_with_verified_clone(source_record, target_record, journal))
        finally:
            journal.close()

        self.assertEqual(run_lsof.call_args_list, [mock.call(source, target), mock.call(target)])

    def test_hard_links_symlinks_and_sparse_files_are_skipped(self) -> None:
        content = b"same-content"
        hard_source = self.root / "hard-source"
        hard_alias = self.root / "hard-alias"
        standalone = self.root / "standalone"
        write_independent(hard_source, content)
        os.link(hard_source, hard_alias)
        write_independent(standalone, content)
        os.symlink(standalone.name, self.root / "symbolic")

        result = app.scan([self.root], self.state, 1)
        self.assertGreaterEqual(result.skipped["existing_hard_link"], 2)
        self.assertGreaterEqual(result.skipped["symbolic_link"], 1)
        self.assertEqual(hard_source.lstat().st_ino, hard_alias.lstat().st_ino)

        with mock.patch.object(app, "extended_flags", return_value=app.EF_IS_SPARSE):
            self.assertEqual(
                app.should_skip_file(standalone, standalone.lstat(), self.root.lstat().st_dev),
                "sparse_file",
            )

    def test_change_after_scan_fails_closed(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"A" * 4096)
        write_independent(target, b"A" * 4096)
        source_record, target_record = self.records_for_pair(source, target)
        write_independent(target, b"B" * 4096)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "race.jsonl")
        try:
            with self.assertRaises(app.DedupeError):
                app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()
        self.assertEqual(source.read_bytes(), b"A" * 4096)
        self.assertEqual(target.read_bytes(), b"B" * 4096)

    def test_open_file_is_refused(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        content = b"open-file" * 65536
        write_independent(source, content)
        write_independent(target, content)
        source_record, target_record = self.records_for_pair(source, target)
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys, time; handle = open(sys.argv[1], 'rb'); time.sleep(30)",
                str(target),
            ]
        )
        try:
            deadline = time.monotonic() + 5
            while holder.pid not in app.run_lsof(target) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertIn(holder.pid, app.run_lsof(target))
            self.state.mkdir(mode=0o700)
            journal = app.Journal(self.state / "open-file.jsonl")
            try:
                with self.assertRaisesRegex(app.DedupeError, "File is open"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
            finally:
                journal.close()
        finally:
            holder.terminate()
            holder.wait(timeout=10)
        self.assertEqual(source.read_bytes(), content)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))

    def test_rollback_restores_the_original_inode(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        content = b"rollback" * 65536
        write_independent(source, content)
        write_independent(target, content)
        original_inode = target.lstat().st_ino
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "rollback.jsonl")
        try:
            with self.assertRaisesRegex(RuntimeError, "fault"):
                app.replace_with_verified_clone(
                    source_record,
                    target_record,
                    journal,
                    after_swap=lambda: (_ for _ in ()).throw(RuntimeError("fault after swap")),
                )
        finally:
            journal.close()
        self.assertEqual(target.lstat().st_ino, original_inode)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))

    def test_external_change_after_swap_is_never_rolled_back(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        original = b"original-content" * 65536
        external = b"external-change" * 65536
        write_independent(source, original)
        write_independent(target, original)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-external-change.jsonl")
        try:
            with self.assertRaises(app.UnsafeTransactionError) as raised:
                app.replace_with_verified_clone(
                    source_record,
                    target_record,
                    journal,
                    after_swap=lambda: write_independent(target, external),
                )
        finally:
            journal.close()

        temporary_files = list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp"))
        self.assertEqual(len(temporary_files), 1)
        message = str(raised.exception)
        self.assertIn("REVIEW NEEDED", message)
        self.assertIn("apfs-dedupe did not delete either file", message)
        self.assertIn("The original file is preserved at", message)
        self.assertIn(str(temporary_files[0]), message)
        self.assertEqual(target.read_bytes(), external)
        self.assertEqual(temporary_files[0].read_bytes(), original)
        result, report = self.recover()
        self.assertEqual(result, 1)
        self.assertTrue(report["manual_action_required"])
        self.assertTrue(temporary_files[0].exists())

    def test_changed_saved_original_after_swap_requires_manual_action(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        original = b"original-content" * 65536
        external = b"external-change" * 65536
        write_independent(source, original)
        write_independent(target, original)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-saved-original-change.jsonl")

        def change_target_and_saved_original() -> None:
            write_independent(target, external)
            temporary = next(self.root.glob(f".*{app.TEMP_MARKER}*.tmp"))
            temporary.write_bytes(b"changed-saved-original")

        try:
            with self.assertRaises(app.UnsafeTransactionError) as raised:
                app.replace_with_verified_clone(
                    source_record,
                    target_record,
                    journal,
                    after_swap=change_target_and_saved_original,
                )
        finally:
            journal.close()

        message = str(raised.exception)
        self.assertIn("ACTION REQUIRED", message)
        self.assertNotIn("original file is preserved", message)
        self.assertNotIn("did not delete either file", message)

    def test_changed_temporary_before_swap_reports_the_unchanged_target(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        content = b"temporary-change-before-swap" * 65536
        write_independent(source, content)
        write_independent(target, content)
        original_inode = target.lstat().st_ino
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-temporary-change.jsonl")
        real_append = journal.append

        def change_temporary_after_preparation(event: str, **fields: object) -> None:
            real_append(event, **fields)
            if event == "prepared":
                temporary = Path(str(fields["temporary"]))
                temporary.unlink()
                write_independent(temporary, b"changed-temporary")

        try:
            with mock.patch.object(
                journal, "append", side_effect=change_temporary_after_preparation
            ):
                with self.assertRaises(app.UnsafeTransactionError) as raised:
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        message = str(raised.exception)
        self.assertIn("SAFETY STOP", message)
        self.assertIn("the target was not replaced", message)
        self.assertIn("Expected temporary-file path", message)
        self.assertNotIn("Temporary file kept at", message)
        self.assertEqual(target.lstat().st_ino, original_inode)
        self.assertEqual(target.read_bytes(), content)

    def test_failed_automatic_restore_requires_manual_action(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        content = b"rollback-failure" * 65536
        write_independent(source, content)
        write_independent(target, content)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-rollback-failure.jsonl")
        real_swap = app.rename_swap
        swap_calls = 0

        def fail_automatic_restore(parent_fd: int, first: str, second: str) -> None:
            nonlocal swap_calls
            swap_calls += 1
            if swap_calls == 2:
                raise OSError("simulated automatic restore failure")
            real_swap(parent_fd, first, second)

        try:
            with mock.patch.object(app, "rename_swap", side_effect=fail_automatic_restore):
                with self.assertRaises(app.UnsafeTransactionError) as raised:
                    app.replace_with_verified_clone(
                        source_record,
                        target_record,
                        journal,
                        after_swap=lambda: (_ for _ in ()).throw(RuntimeError("fault")),
                    )
        finally:
            journal.close()

        message = str(raised.exception)
        self.assertIn("ACTION REQUIRED", message)
        self.assertIn("automatic restore could not be completed", message)
        self.assertNotIn("original file is preserved", message)
        self.assertNotIn("did not delete either file", message)

    def test_recover_removes_a_verified_post_commit_backup(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        content = b"recoverable" * 65536
        write_independent(source, content)
        write_independent(target, content)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-post-commit-cleanup.jsonl")
        original_unlink = app.unlink_at_and_sync

        def fail_temporary_unlink(directory_fd: int, name: str) -> None:
            if app.TEMP_MARKER in name:
                raise OSError("simulated cleanup failure")
            original_unlink(directory_fd, name)

        try:
            with mock.patch.object(app, "unlink_at_and_sync", side_effect=fail_temporary_unlink):
                with self.assertRaisesRegex(OSError, "simulated cleanup failure"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        temporary_files = list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp"))
        self.assertEqual(len(temporary_files), 1)
        self.assertEqual(target.read_bytes(), content)
        entries = [json.loads(line) for line in journal.path.read_text(encoding="utf-8").splitlines()]
        expected_metadata = next(entry["metadata"] for entry in entries if entry["event"] == "prepared")
        self.assertEqual(app.serialize_metadata(app.metadata_snapshot(temporary_files[0])), expected_metadata)
        self.assertEqual(app.serialize_metadata(app.metadata_snapshot(target)), expected_metadata)
        result, report = self.recover()
        self.assertEqual(result, 0, report)
        self.assertEqual(report["removed_temporary_files"], [str(temporary_files[0])])
        self.assertFalse(temporary_files[0].exists())

    def test_recover_does_not_claim_a_temporary_was_kept_after_cleanup_sync_fails(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        content = b"cleanup-sync-failure" * 65536
        write_independent(source, content)
        write_independent(target, content)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-cleanup-sync-failure.jsonl")
        original_unlink = app.unlink_at_and_sync

        def fail_initial_cleanup(directory_fd: int, name: str) -> None:
            if app.TEMP_MARKER in name:
                raise OSError("simulated initial cleanup failure")
            original_unlink(directory_fd, name)

        try:
            with mock.patch.object(app, "unlink_at_and_sync", side_effect=fail_initial_cleanup):
                with self.assertRaisesRegex(OSError, "simulated initial cleanup failure"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        temporary = next(self.root.glob(f".*{app.TEMP_MARKER}*.tmp"))

        def unlink_then_fail_sync(directory_fd: int, name: str) -> None:
            os.unlink(name, dir_fd=directory_fd)
            raise OSError("simulated directory sync failure")

        with mock.patch.object(app, "unlink_at_and_sync", side_effect=unlink_then_fail_sync):
            result, report = self.recover()

        self.assertEqual(result, 1)
        self.assertFalse(temporary.exists())
        message = report["manual_action_required"][0]
        self.assertIn("recovery could not be confirmed", message)
        self.assertIn("Check whether the temporary-file path still exists", message)
        self.assertNotIn("temporary file was kept", message)

    def test_recover_accepts_journaled_added_provenance_for_an_ordinary_target(self) -> None:
        source = self.root / "source.js"
        target = self.root / "target.php"
        content = b"recoverable provenance" * 65536
        write_independent(source, content)
        write_independent(target, content)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-provenance-recover.jsonl")
        simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
        original_unlink = app.unlink_at_and_sync

        def fail_temporary_unlink(directory_fd: int, name: str) -> None:
            if app.TEMP_MARKER in name:
                raise OSError("simulated cleanup failure")
            original_unlink(directory_fd, name)

        try:
            with mock.patch.object(app, "metadata_snapshot", side_effect=simulated_snapshot), mock.patch.object(
                app, "unlink_at_and_sync", side_effect=fail_temporary_unlink
            ):
                with self.assertRaisesRegex(OSError, "simulated cleanup failure"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        temporary = next(self.root.glob(f".*{app.TEMP_MARKER}*.tmp"))
        entries = [json.loads(line) for line in journal.path.read_text(encoding="utf-8").splitlines()]
        prepared = next(entry for entry in entries if entry["event"] == "prepared")
        self.assertTrue(prepared["provenance_tolerated"])
        with mock.patch.object(app, "metadata_snapshot", side_effect=simulated_snapshot):
            result, report = self.recover()
        self.assertEqual(result, 0, report)
        self.assertEqual(report["removed_temporary_files"], [str(temporary)])
        self.assertFalse(temporary.exists())

    def test_recover_refuses_added_provenance_without_its_journal_marker(self) -> None:
        source = self.root / "source.js"
        target = self.root / "target.php"
        content = b"unmarked provenance" * 65536
        write_independent(source, content)
        write_independent(target, content)
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-provenance-unmarked.jsonl")
        simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
        original_unlink = app.unlink_at_and_sync

        def fail_temporary_unlink(directory_fd: int, name: str) -> None:
            if app.TEMP_MARKER in name:
                raise OSError("simulated cleanup failure")
            original_unlink(directory_fd, name)

        try:
            with mock.patch.object(app, "metadata_snapshot", side_effect=simulated_snapshot), mock.patch.object(
                app, "unlink_at_and_sync", side_effect=fail_temporary_unlink
            ):
                with self.assertRaisesRegex(OSError, "simulated cleanup failure"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        entries = [json.loads(line) for line in journal.path.read_text(encoding="utf-8").splitlines()]
        for entry in entries:
            if entry["event"] == "prepared":
                entry["provenance_tolerated"] = False
        journal.path.write_text(
            "".join(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n" for entry in entries),
            encoding="utf-8",
        )
        temporary = next(self.root.glob(f".*{app.TEMP_MARKER}*.tmp"))
        with mock.patch.object(app, "metadata_snapshot", side_effect=simulated_snapshot):
            result, report = self.recover()
        self.assertEqual(result, 1)
        self.assertTrue(report["manual_action_required"])
        self.assertIn("Automatic cleanup was skipped", report["manual_action_required"][0])
        self.assertIn("temporary file was kept", report["manual_action_required"][0])
        self.assertTrue(temporary.exists())

    def test_recover_refuses_intermediate_symlink_outside_root(self) -> None:
        recovery_parent = self.root / "recovery"
        target = recovery_parent / "target"
        temporary = recovery_parent / f".target{app.TEMP_MARKER}{uuid.uuid4().hex}.tmp"
        outside = self.root.parent / f"outside-recovery-{uuid.uuid4().hex}"
        self.addCleanup(shutil.rmtree, outside, True)
        content = b"recovery confinement" * 4096
        write_independent(target, content)
        write_independent(temporary, content)
        target_stat = target.lstat()
        future_atime_ns = time.time_ns() + 48 * 60 * 60 * 1_000_000_000
        os.utime(target, ns=(future_atime_ns, target_stat.st_mtime_ns))
        expected = app.metadata_snapshot(target)
        app.copy_target_metadata(target, temporary)
        app.set_birthtime(temporary, expected.birthtime_ns)
        app.restore_file_times(temporary, expected)
        digest, _ = app.stable_digest(target)
        app.restore_file_times(target, expected)
        temporary_digest, _ = app.stable_digest(temporary)
        app.restore_file_times(temporary, expected)
        self.assertEqual(temporary_digest, digest)
        self.assertEqual(app.metadata_snapshot(target), expected)
        self.assertEqual(app.metadata_snapshot(temporary), expected)

        self.state.mkdir(mode=0o700)
        journal = app.Journal(self.state / "run-recovery-symlink.jsonl")
        try:
            journal.append(
                "prepared",
                source=str(self.root / "source"),
                target=str(target),
                temporary=str(temporary),
                digest=digest,
                metadata=app.serialize_metadata(expected),
                provenance_tolerated=False,
            )
        finally:
            journal.close()

        recovery_parent.rename(outside)
        os.symlink(outside, recovery_parent, target_is_directory=True)
        outside_target = outside / target.name
        outside_temporary = outside / temporary.name
        sentinel = outside / "sentinel"
        write_independent(sentinel, b"outside sentinel")
        target_identity = app.identity_from_stat(outside_target.lstat())
        temporary_identity = app.identity_from_stat(outside_temporary.lstat())

        result, report = self.recover()

        self.assertEqual(result, 1)
        self.assertEqual(report["removed_temporary_files"], [])
        self.assertTrue(report["manual_action_required"])
        self.assertIn("recovery could not be confirmed", report["manual_action_required"][0])
        self.assertIn(
            "Check whether the temporary-file path still exists",
            report["manual_action_required"][0],
        )
        self.assertEqual(app.identity_from_stat(outside_target.lstat()), target_identity)
        self.assertEqual(app.identity_from_stat(outside_temporary.lstat()), temporary_identity)
        self.assertEqual(outside_target.read_bytes(), content)
        self.assertEqual(outside_temporary.read_bytes(), content)
        self.assertEqual(sentinel.read_bytes(), b"outside sentinel")

    def test_second_application_is_idempotent(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"idempotent" * 1000)
        write_independent(target, b"idempotent" * 1000)
        self.assertTrue(self.replace(source, target))
        target_inode = target.lstat().st_ino
        self.assertFalse(self.replace(source, target))
        self.assertEqual(target.lstat().st_ino, target_inode)

    def test_already_cloned_pair_skips_expensive_revalidation(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"already cloned" * 1000)
        write_independent(target, b"already cloned" * 1000)
        self.assertTrue(self.replace(source, target))
        source_record, target_record = self.records_for_pair(source, target)
        self.state.mkdir(mode=0o700, exist_ok=True)
        journal = app.Journal(self.state / "idempotent-fast-path.jsonl")
        try:
            with mock.patch.object(app, "current_record_matches", side_effect=AssertionError), mock.patch.object(
                app, "assert_quiescent", side_effect=AssertionError
            ):
                self.assertFalse(app.replace_with_verified_clone(source_record, target_record, journal))
        finally:
            journal.close()

    def test_successful_default_apply_removes_its_state_directory(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"clean default state" * 1000)
        write_independent(target, b"clean default state" * 1000)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = app.run_apply([self.root], None, 1)
        report = json.loads(output.getvalue())
        self.assertEqual(result, 0)
        self.assertFalse((self.root / app.DEFAULT_STATE_DIRECTORY).exists())
        self.assertIsNone(report["journal"])
        self.assertFalse(report["state_retained"])
        self.assertEqual(app.clone_id(source), app.clone_id(target))


    def test_a_failed_replacement_is_skipped_and_apply_continues(self) -> None:
        source_one = self.root / "source-one"
        target_one = self.root / "target-one"
        source_two = self.root / "source-two"
        target_two = self.root / "target-two"
        write_independent(source_one, b"content-one" * 1000)
        write_independent(target_one, b"content-one" * 1000)
        write_independent(source_two, b"content-two" * 1000)
        write_independent(target_two, b"content-two" * 1000)

        real = app.replace_with_verified_clone

        def flaky(source, target, journal, after_swap=None):
            if target.path == target_one:
                raise app.DedupeError(f"Target metadata could not be preserved: {target.path}")
            return real(source, target, journal, after_swap)

        stdout = io.StringIO()
        stderr = io.StringIO()
        progress = app.ConsoleProgress(stderr, interactive=False)
        with contextlib.redirect_stdout(stdout), mock.patch.object(
            app, "replace_with_verified_clone", side_effect=flaky
        ):
            result = app.run_apply([self.root], self.state, 1, progress)

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertRegex(
            stderr.getvalue(),
            r"Apply: [12]/2 \([0-9]+%\); .*skipped safely: 1",
        )
        self.assertIn("1 target metadata could not be preserved", stderr.getvalue())
        # La cible ratée est intacte, la seconde paire est clonée, pas de temporaire.
        self.assertEqual(target_one.read_bytes(), b"content-one" * 1000)
        self.assertEqual(app.clone_id(source_two), app.clone_id(target_two))
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))
        journal_events = [
            json.loads(line)["event"]
            for line in next(self.state.glob("run-*.jsonl")).read_text(encoding="utf-8").splitlines()
        ]
        self.assertNotIn("skipped_replacement", journal_events)

    def test_apply_report_is_compact_and_does_not_expose_skipped_paths(self) -> None:
        source = self.root / "a-source"
        target = self.root / "b-target"
        write_independent(source, b"compact apply report" * 1000)
        write_independent(target, b"compact apply report" * 1000)

        def refuse(source, target, journal, after_swap=None):
            raise app.DedupeError(f"Target metadata could not be preserved: {target.path}")

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), mock.patch.object(
            app, "replace_with_verified_clone", side_effect=refuse
        ):
            result = app.run_apply([self.root], self.state, 1)

        report = json.loads(stdout.getvalue())
        self.assertEqual(result, 0)
        self.assertNotIn("groups", report)
        self.assertNotIn("errors", report)
        self.assertNotIn("skipped_replacements", report)
        self.assertEqual(report["skipped_replacements_count"], 1)
        self.assertEqual(
            report["skipped_replacement_reasons"],
            {"target metadata could not be preserved": 1},
        )
        self.assertNotIn(str(target), stdout.getvalue())

    def test_provenance_refusal_is_cached_before_the_second_replacement(self) -> None:
        source = self.root / "a-source"
        first_target = self.root / "b-target"
        second_target = self.root / "c-target"
        data = b"provenance cache" * 1000
        for path in (source, first_target, second_target):
            write_independent(path, data)
        first_target.chmod(0o755)
        second_target.chmod(0o755)
        first_target_inode = first_target.lstat().st_ino
        second_target_inode = second_target.lstat().st_ino
        calls: list[Path] = []

        def refuse_first(source, target, journal, after_swap=None):
            calls.append(target.path)
            if target.path == first_target:
                raise app.ProvenancePreflightError(
                    "Target metadata could not be preserved (added xattrs: com.apple.provenance)"
                )
            raise AssertionError("Le cache de provenance devait éviter ce second remplacement")

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), mock.patch.object(
            app, "provenance_preflight_signature", return_value=(1, (), ())
        ), mock.patch.object(app, "replace_with_verified_clone", side_effect=refuse_first):
            result = app.run_apply([self.root], self.state, 1)

        report = json.loads(stdout.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual(calls, [first_target])
        self.assertEqual(first_target.lstat().st_ino, first_target_inode)
        self.assertEqual(second_target.lstat().st_ino, second_target_inode)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))
        self.assertEqual(report["applied"], 0)
        self.assertEqual(report["skipped_replacements_count"], 2)
        self.assertEqual(
            report["skipped_replacement_reasons"],
            {"com.apple.provenance not supported": 2},
        )

    def test_protected_provenance_cache_does_not_hide_an_ordinary_target(self) -> None:
        source = self.root / "a-source"
        protected_target = self.root / "b-protected"
        ordinary_target = self.root / "c-ordinary"
        data = b"provenance cache classification" * 1000
        for path in (source, protected_target, ordinary_target):
            write_independent(path, data)
        protected_target.chmod(0o755)
        calls: list[Path] = []

        def refuse_protected_then_visit_ordinary(source, target, journal, after_swap=None):
            calls.append(target.path)
            if target.path == protected_target:
                raise app.ProvenancePreflightError(
                    "Target metadata could not be preserved (added xattrs: com.apple.provenance)"
                )
            return False

        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
            app, "provenance_preflight_signature", return_value=(1, (), ())
        ), mock.patch.object(
            app,
            "replace_with_verified_clone",
            side_effect=refuse_protected_then_visit_ordinary,
        ):
            result = app.run_apply([self.root], self.state, 1)

        self.assertEqual(result, 0)
        self.assertEqual(calls, [protected_target, ordinary_target])

    def test_non_provenance_refusal_is_not_cached(self) -> None:
        source = self.root / "a-source"
        first_target = self.root / "b-target"
        second_target = self.root / "c-target"
        data = b"ordinary metadata refusal" * 1000
        for path in (source, first_target, second_target):
            write_independent(path, data)
        calls: list[Path] = []

        def refuse_then_skip(source, target, journal, after_swap=None):
            calls.append(target.path)
            if target.path == first_target:
                raise app.DedupeError("Target metadata could not be preserved: test")
            return False

        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
            app, "provenance_preflight_signature", return_value=(1, (), ())
        ), mock.patch.object(app, "replace_with_verified_clone", side_effect=refuse_then_skip):
            result = app.run_apply([self.root], self.state, 1)

        self.assertEqual(result, 0)
        self.assertEqual(calls, [first_target, second_target])

    def test_provenance_cache_does_not_cross_an_xattr_signature(self) -> None:
        source = self.root / "a-source"
        first_target = self.root / "b-target"
        second_target = self.root / "c-target"
        data = b"provenance signature" * 1000
        for path in (source, first_target, second_target):
            write_independent(path, data)
        first_target.chmod(0o755)
        second_target.chmod(0o755)
        calls: list[Path] = []

        def signature(source, target):
            if target.path == first_target:
                return 1, (), ()
            return 1, (), (("com.example.different", "hash"),)

        def refuse_then_skip(source, target, journal, after_swap=None):
            calls.append(target.path)
            if target.path == first_target:
                raise app.ProvenancePreflightError(
                    "Target metadata could not be preserved (added xattrs: com.apple.provenance)"
                )
            return False

        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
            app, "provenance_preflight_signature", side_effect=signature
        ), mock.patch.object(app, "replace_with_verified_clone", side_effect=refuse_then_skip):
            result = app.run_apply([self.root], self.state, 1)

        self.assertEqual(result, 0)
        self.assertEqual(calls, [first_target, second_target])

    def test_an_unsafe_transaction_error_stops_apply_immediately(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"unsafe-transaction" * 1000)
        write_independent(target, b"unsafe-transaction" * 1000)

        def unsafe(source, target, journal, after_swap=None):
            raise app.UnsafeTransactionError("ACTION REQUIRED: automatic restore failed. Keep X.")

        self.state.mkdir(mode=0o700, exist_ok=True)
        with mock.patch.object(app, "replace_with_verified_clone", side_effect=unsafe):
            with self.assertRaises(app.UnsafeTransactionError):
                app.run_apply([self.root], self.state, 1)
        # Aucun remplacement committed ; la cible est intacte.
        self.assertEqual(target.read_bytes(), b"unsafe-transaction" * 1000)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))

    def test_sigint_is_deferred_until_the_current_transaction_finishes(self) -> None:
        first_source = self.root / "a-source"
        first_target = self.root / "a-target"
        second_source = self.root / "b-source"
        second_target = self.root / "b-target"
        write_independent(first_source, b"first interrupt group" * 1000)
        write_independent(first_target, b"first interrupt group" * 1000)
        write_independent(second_source, b"second interrupt group" * 1000)
        write_independent(second_target, b"second interrupt group" * 1000)

        real_replace = app.replace_with_verified_clone
        original_handler = signal.getsignal(signal.SIGINT)
        active_handler: list[object] = []
        triggered = False

        def fake_signal(signum: int, handler: object) -> object:
            self.assertEqual(signum, signal.SIGINT)
            previous = active_handler[0] if active_handler else original_handler
            active_handler[:] = [handler]
            return previous

        def interrupt_after_swap(source, target, journal, after_swap=None):
            nonlocal triggered
            if triggered:
                return real_replace(source, target, journal, after_swap)

            def request_interruption() -> None:
                nonlocal triggered
                handler = active_handler[0]
                self.assertTrue(callable(handler))
                handler(signal.SIGINT, None)
                triggered = True
                if after_swap is not None:
                    after_swap()

            return real_replace(source, target, journal, request_interruption)

        stdout = io.StringIO()
        stderr = io.StringIO()
        progress = app.ConsoleProgress(stderr, interactive=False)
        with contextlib.redirect_stdout(stdout), mock.patch.object(app.signal, "signal", side_effect=fake_signal), mock.patch.object(
            app, "replace_with_verified_clone", side_effect=interrupt_after_swap
        ):
            result = app.run_apply([self.root], self.state, 1, progress)

        journal_path = next(self.state.glob("run-*.jsonl"))
        events = [json.loads(line)["event"] for line in journal_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(result, 130)
        self.assertTrue(triggered)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("STOPPED CLEANLY", stderr.getvalue())
        self.assertNotIn('"groups"', stderr.getvalue())
        self.assertNotIn(str(first_target), stderr.getvalue())
        self.assertEqual(events.count("prepared"), 1)
        self.assertEqual(events.count("swapped"), 1)
        self.assertEqual(events.count("completed"), 1)
        self.assertEqual(events[-1], "run_interrupted")
        first_group_is_shared = app.clone_id(first_source) == app.clone_id(first_target)
        second_group_is_shared = app.clone_id(second_source) == app.clone_id(second_target)
        self.assertNotEqual(first_group_is_shared, second_group_is_shared)
        self.assertFalse(list(self.root.glob(f".*{app.TEMP_MARKER}*.tmp")))
        self.assertEqual(active_handler, [original_handler])

    def test_apply_progress_stays_outside_the_recovery_journal(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"console progress" * 1000)
        write_independent(target, b"console progress" * 1000)
        stdout = io.StringIO()
        stderr = io.StringIO()
        progress = app.ConsoleProgress(stderr, interactive=False)

        with contextlib.redirect_stdout(stdout):
            result = app.run_apply([self.root], self.state, 1, progress)

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Scan: walking", stderr.getvalue())
        self.assertIn("Apply complete", stderr.getvalue())
        journal_path = next(self.state.glob("run-*.jsonl"))
        entries = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(entries[0]["event"], "run_started")
        self.assertEqual(entries[-1]["event"], "run_completed")
        self.assertNotIn("Apply complete", journal_path.read_text(encoding="utf-8"))

    def test_terminal_progress_updates_a_single_live_line(self) -> None:
        output = io.StringIO()
        progress = app.ConsoleProgress(output, interactive=True)

        progress.update("Scan: SHA-256", 1, 2)
        progress.update("Scan: SHA-256", 2, 2)
        progress.finish()

        self.assertIn("\rapfs-dedupe: Scan: SHA-256: 1/2", output.getvalue())
        self.assertIn("2/2 (100%)", output.getvalue())
        self.assertTrue(output.getvalue().endswith("\n"))

    def test_recover_removes_a_clean_default_state_directory(self) -> None:
        state = self.root / app.DEFAULT_STATE_DIRECTORY
        state.mkdir(mode=0o700)
        journal = app.Journal(state / "run-completed.jsonl")
        try:
            journal.append("run_started", root=str(self.root), version=app.VERSION)
            journal.append("run_completed", completed=0)
        finally:
            journal.close()

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = app.run_recover([self.root], None)
        report = json.loads(output.getvalue())
        self.assertEqual(result, 0)
        self.assertTrue(report["state_cleaned"])
        self.assertFalse(state.exists())

    def test_recover_removes_a_clean_interrupted_state_directory(self) -> None:
        state = self.root / app.DEFAULT_STATE_DIRECTORY
        state.mkdir(mode=0o700)
        journal = app.Journal(state / "run-interrupted.jsonl")
        try:
            journal.append("run_started", root=str(self.root), version=app.VERSION)
            journal.append("run_interrupted", completed=0, processed=0, skipped_replacements=0)
        finally:
            journal.close()

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = app.run_recover([self.root], None)
        report = json.loads(output.getvalue())
        self.assertEqual(result, 0)
        self.assertTrue(report["state_cleaned"])
        self.assertFalse(state.exists())

    def test_near_duplicates_are_not_grouped(self) -> None:
        baseline = bytearray(b"same" * 4096)
        for index, replacement in ((0, b"A"), (len(baseline) // 2, b"B"), (-1, b"C")):
            candidate = bytearray(baseline)
            candidate[index : index + 1] = replacement
            write_independent(self.root / f"different-{index}", bytes(candidate))
        result = app.scan([self.root], self.state, 1)
        self.assertFalse(result.errors, result.errors)
        self.assertEqual(result.groups, [])

    def test_parallel_scan_matches_sequential_scan_without_mutation(self) -> None:
        first = b"first duplicate group" * 4096
        second = b"second duplicate group" * 4096
        paths: list[Path] = []
        for index in range(5):
            path = self.root / "z-first" / f"{4 - index}.bin"
            write_independent(path, first)
            paths.append(path)
        for index in range(5):
            path = self.root / "a-second" / f"{index}.bin"
            write_independent(path, second)
            paths.append(path)
        near_duplicate = self.root / "near-duplicate.bin"
        write_independent(near_duplicate, first[:-1] + b"X")
        paths.append(near_duplicate)
        before = {
            path: (path.read_bytes(), app.identity_from_stat(path.lstat()))
            for path in paths
        }

        sequential = app.scan([self.root], self.state, 1, workers=1)
        parallel = app.scan([self.root], self.state, 1, workers=8)
        parallel_again = app.scan([self.root], self.state, 1, workers=8)

        self.assertEqual(app.report(parallel), app.report(sequential))
        self.assertEqual(app.report(parallel_again), app.report(sequential))
        self.assertFalse(self.state.exists())
        self.assertFalse(list(self.root.rglob(f"*{app.TEMP_MARKER}*.tmp")))
        for path, expected in before.items():
            self.assertEqual((path.read_bytes(), app.identity_from_stat(path.lstat())), expected)

    def test_scan_rejects_zero_workers_before_reading(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"workers validation" * 1000)
        write_independent(target, b"workers validation" * 1000)
        before = (source.lstat().st_ino, target.lstat().st_ino)

        for workers in (0, app.MAX_SCAN_WORKERS + 1):
            with self.assertRaisesRegex(app.DedupeError, "--workers"):
                app.scan([self.root], self.state, 1, workers=workers)

        self.assertEqual((source.lstat().st_ino, target.lstat().st_ino), before)
        self.assertFalse(self.state.exists())

    def test_unicode_and_spaces_are_supported_but_newline_names_are_skipped(self) -> None:
        source = self.root / "sauvegarde avec espace" / "résumé 🧪.txt"
        target = self.root / "travail -- copie" / "résumé 🧪.txt"
        write_independent(source, b"unicode and spaces" * 1000)
        write_independent(target, b"unicode and spaces" * 1000)
        newline_source = self.root / "ligne\nsource"
        newline_target = self.root / "ligne\ncible"
        write_independent(newline_source, b"must stay separate")
        write_independent(newline_target, b"must stay separate")

        self.assertTrue(self.replace(source, target))
        result = app.scan([self.root], self.state, 1)
        self.assertGreaterEqual(result.skipped["ambiguous_name"], 2)
        self.assertEqual(newline_source.read_bytes(), newline_target.read_bytes())

    def test_clone_reclaims_space_on_a_fresh_apfs_volume(self) -> None:
        if os.environ.get("APFS_DEDUPE_ASSERT_SPACE") != "1":
            self.skipTest("APFS_DEDUPE_ASSERT_SPACE non défini")
        source = self.root / "source.bin"
        target = self.root / "target.bin"
        size = 16 * 1024 * 1024
        content = os.urandom(size)
        write_independent(source, content)
        write_independent(target, content)
        before = os.statvfs(self.root).f_bavail * os.statvfs(self.root).f_frsize
        self.assertTrue(self.replace(source, target))
        after = os.statvfs(self.root).f_bavail * os.statvfs(self.root).f_frsize
        self.assertGreaterEqual(after - before, size // 2)

    def test_cli_audit_then_direct_apply(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        write_independent(source, b"cli" * 10000)
        write_independent(target, b"cli" * 10000)
        source_inode = source.lstat().st_ino
        target_inode = target.lstat().st_ino
        audit = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), "audit", str(self.root)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(audit.returncode, 0, audit.stderr)
        self.assertEqual(json.loads(audit.stdout)["duplicate_files"], 1)
        self.assertIn("Scan: walking", audit.stderr)
        self.assertIn("workers: 1", audit.stderr)
        self.assertIn("Scan complete", audit.stderr)
        self.assertEqual(source.lstat().st_ino, source_inode)
        self.assertEqual(target.lstat().st_ino, target_inode)
        invalid_size = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), "audit", str(self.root), "--min-size", "0"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(invalid_size.returncode, 2)
        invalid_workers = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), "audit", str(self.root), "--workers", "0"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(invalid_workers.returncode, 2)
        self.assertEqual(invalid_workers.stdout, "")
        invalid_workers_high = subprocess.run(
            [
                sys.executable,
                str(PROJECT / "apfs_dedupe.py"),
                "audit",
                str(self.root),
                "--workers",
                str(app.MAX_SCAN_WORKERS + 1),
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(invalid_workers_high.returncode, 2)
        self.assertEqual(invalid_workers_high.stdout, "")
        self.assertEqual(source.lstat().st_ino, source_inode)
        self.assertEqual(target.lstat().st_ino, target_inode)
        applied = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), str(self.root)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(applied.stdout, "")
        self.assertIn("Apply:", applied.stderr)
        self.assertIn("Apply complete", applied.stderr)
        self.assertEqual(app.clone_id(source), app.clone_id(target))

        explicit_source = self.root / "explicit-source"
        explicit_target = self.root / "explicit-target"
        write_independent(explicit_source, b"explicit apply" * 10000)
        write_independent(explicit_target, b"explicit apply" * 10000)
        explicit = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), "apply", str(self.root)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertEqual(explicit.stdout, "")
        self.assertEqual(app.clone_id(explicit_source), app.clone_id(explicit_target))

        legacy_source = self.root / "legacy-source"
        legacy_target = self.root / "legacy-target"
        write_independent(legacy_source, b"legacy confirm" * 10000)
        write_independent(legacy_target, b"legacy confirm" * 10000)
        legacy = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), "apply", str(self.root), "--confirm"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(legacy.returncode, 0, legacy.stderr)
        self.assertEqual(legacy.stdout, "")
        self.assertEqual(app.clone_id(legacy_source), app.clone_id(legacy_target))

    def test_cli_implicit_apply_preserves_apply_options(self) -> None:
        source = self.root / "source"
        target = self.root / "target"
        state = self.root / "custom-state"
        write_independent(source, b"implicit options" * 10000)
        write_independent(target, b"implicit options" * 10000)

        applied = subprocess.run(
            [
                sys.executable,
                str(PROJECT / "apfs_dedupe.py"),
                str(self.root),
                "--min-size",
                "1",
                "--workers",
                "1",
                "--state-dir",
                str(state),
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(applied.stdout, "")
        self.assertTrue(list(state.glob("run-*.jsonl")))
        self.assertTrue(state.exists())
        self.assertEqual(app.clone_id(source), app.clone_id(target))

    def test_main_reports_keyboard_interrupt_without_traceback(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), mock.patch.object(
            app, "run_apply", side_effect=KeyboardInterrupt
        ):
            result = app.main(["apply", str(self.root)])

        self.assertEqual(result, 130)
        self.assertIn("INTERRUPTED", stderr.getvalue())
        self.assertIn("temporary files may remain", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_main_reports_a_protective_stop_without_calling_it_a_failure(self) -> None:
        stderr = io.StringIO()
        protected = app.UnsafeTransactionError(
            "REVIEW NEEDED: the target changed.\n"
            "apfs-dedupe: Data status: the original file was preserved."
        )
        with contextlib.redirect_stderr(stderr), mock.patch.object(
            app, "run_apply", side_effect=protected
        ):
            result = app.main(["apply", str(self.root)])

        self.assertEqual(result, 2)
        self.assertIn("REVIEW NEEDED", stderr.getvalue())
        self.assertIn("Data status", stderr.getvalue())
        self.assertNotIn("ERROR", stderr.getvalue())
        self.assertNotIn("failed", stderr.getvalue().lower())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_cli_relative_path_disambiguates_a_directory_named_audit(self) -> None:
        target_root = self.root / "audit"
        source = target_root / "source"
        target = target_root / "target"
        write_independent(source, b"directory named audit" * 10000)
        write_independent(target, b"directory named audit" * 10000)

        applied = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), "./audit"],
            cwd=self.root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(applied.stdout, "")
        self.assertEqual(app.clone_id(source), app.clone_id(target))

    def test_missing_target_is_rejected_without_creating_it(self) -> None:
        missing = self.root / "does-not-exist"
        applied = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), str(missing)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(applied.returncode, 2)
        self.assertFalse(missing.exists())

    def test_copied_real_source_tree_is_deduplicated_without_touching_the_source(self) -> None:
        configured_source = os.environ.get("APFS_DEDUPE_SOURCE_ROOT")
        if not configured_source:
            self.skipTest("APFS_DEDUPE_SOURCE_ROOT non défini")
        source_root = Path(configured_source).resolve()
        self.assertTrue(source_root.is_dir())
        copy_a = self.root / "source-copy-a"
        copy_b = self.root / "source-copy-b"
        copied = copy_tree_by_bytes(source_root, copy_a)
        self.assertTrue(copied, "La fixture source ne contenait aucun fichier régulier")
        copy_tree_by_bytes(source_root, copy_b)
        selected = next(relative for relative in copied if (copy_a / relative).stat().st_size > 0)
        source_baseline = (copy_a / selected).read_bytes()

        with contextlib.redirect_stdout(io.StringIO()):
            result = app.run_apply([self.root], None, 1)
        self.assertEqual(result, 0)
        self.assertEqual((copy_a / selected).read_bytes(), source_baseline)
        self.assertEqual(app.clone_id(copy_a / selected), app.clone_id(copy_b / selected))

        with (copy_b / selected).open("r+b") as handle:
            handle.seek(0)
            handle.write(b"X")
        self.assertEqual((copy_a / selected).read_bytes(), source_baseline)

    def test_scan_finds_duplicates_across_multiple_roots(self) -> None:
        root_a = self.root / "a"
        root_b = self.root / "b"
        root_a.mkdir()
        root_b.mkdir()
        content = b"cross-root duplicate" * 4096
        asset_a = root_a / "asset.bin"
        asset_b = root_b / "asset.bin"
        write_independent(asset_a, content)
        write_independent(asset_b, content)

        result = app.scan([root_a, root_b], self.state, 1)

        self.assertFalse(result.errors, result.errors)
        self.assertEqual(len(result.groups), 1)
        paths = {record.path for record in result.groups[0]}
        self.assertEqual(len(paths), 2)
        self.assertIn(asset_a, paths)
        self.assertIn(asset_b, paths)
        # Les racines sont reportées telles quelles (chemins absolus, ordre conservé).
        self.assertEqual([str(r) for r in result.roots], [str(root_a), str(root_b)])

    def test_apply_clones_across_multiple_roots(self) -> None:
        root_a = self.root / "a"
        root_b = self.root / "b"
        root_a.mkdir()
        root_b.mkdir()
        content = b"cross-root clone" * 4096
        asset_a = root_a / "asset.bin"
        asset_b = root_b / "asset.bin"
        write_independent(asset_a, content)
        write_independent(asset_b, content)
        self.assertNotEqual(app.clone_id(asset_a), app.clone_id(asset_b))

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = app.run_apply([root_a, root_b], self.state, 1)
        report = json.loads(output.getvalue())
        self.assertEqual(result, 0, report)

        # Clone APFS franchissant la frontière entre les deux racines.
        self.assertEqual(app.clone_id(asset_a), app.clone_id(asset_b))
        self.assertEqual(asset_a.lstat().st_nlink, 1)
        self.assertEqual(asset_b.lstat().st_nlink, 1)
        # Le copy-on-write isole les écritures : modifier a/asset laisse b/asset intact.
        with asset_a.open("r+b") as handle:
            handle.seek(0)
            handle.write(b"PRIVATE")
        self.assertEqual(asset_b.read_bytes(), content)
        self.assertFalse(list(root_a.glob(f".*{app.TEMP_MARKER}*.tmp")))
        self.assertFalse(list(root_b.glob(f".*{app.TEMP_MARKER}*.tmp")))

    def test_recover_removes_temporary_under_second_root(self) -> None:
        root_a = self.root / "a"
        root_b = self.root / "b"
        root_a.mkdir()
        root_b.mkdir()
        content = b"cross-root recoverable" * 65536
        source = root_a / "source"
        target = root_b / "target"
        write_independent(source, content)
        write_independent(target, content)

        result = app.scan([root_a, root_b], self.state, 1)
        self.assertFalse(result.errors, result.errors)
        by_path = {record.path: record for group in result.groups for record in group}
        source_record = by_path[source]
        target_record = by_path[target]

        # Le journal d'état par défaut se crée sous la première racine (roots[0]).
        state_directory = root_a / app.DEFAULT_STATE_DIRECTORY
        state_directory.mkdir(mode=0o700)
        journal = app.Journal(state_directory / "run-cross-root-recover.jsonl")
        original_unlink = app.unlink_at_and_sync

        def fail_temporary_unlink(directory_fd: int, name: str) -> None:
            if app.TEMP_MARKER in name:
                raise OSError("simulated cleanup failure")
            original_unlink(directory_fd, name)

        try:
            with mock.patch.object(app, "unlink_at_and_sync", side_effect=fail_temporary_unlink):
                with self.assertRaisesRegex(OSError, "simulated cleanup failure"):
                    app.replace_with_verified_clone(source_record, target_record, journal)
        finally:
            journal.close()

        temporary_files = list(root_b.glob(f".*{app.TEMP_MARKER}*.tmp"))
        self.assertEqual(len(temporary_files), 1, temporary_files)
        temporary = temporary_files[0]
        self.assertEqual(target.read_bytes(), content)

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result_code = app.run_recover([root_a, root_b], None)
        report = json.loads(output.getvalue())
        self.assertEqual(result_code, 0, report)
        self.assertEqual(report["removed_temporary_files"], [str(temporary)])
        self.assertFalse(temporary.exists())

    def test_normalize_roots_merges_contained_paths_with_warning(self) -> None:
        outer = self.root
        inner = self.root / "sub"
        inner.mkdir()

        roots, dropped = app.normalize_roots([outer, inner])

        self.assertEqual([str(r) for r in roots], [str(outer.absolute())])
        # Le chemin contenu dans un autre est fusionné (ignoré), pas conservé.
        self.assertEqual([str(r) for r in dropped], [str(inner.absolute())])

    def test_normalize_roots_rejects_different_devices(self) -> None:
        root_a = self.root / "a"
        root_b = self.root / "b"
        root_a.mkdir()
        root_b.mkdir()
        real_validate_root = app.validate_root

        # Deux répertoires réels mais présents comme étant sur des volumes distincts :
        # on ne mocke que validate_root (appelé par normalize_roots pour lire st_dev),
        # sans toucher au reste du module.
        def fake_validate_root(path: Path) -> os.stat_result:
            real = real_validate_root(path)
            values = list(real)
            values[2] = 100 if path == root_a.absolute() else 200
            return os.stat_result(values)

        with mock.patch.object(app, "validate_root", side_effect=fake_validate_root):
            with self.assertRaisesRegex(app.DedupeError, "same APFS volume"):
                app.normalize_roots([root_a, root_b])

    def test_cli_warns_when_a_target_is_contained_in_another(self) -> None:
        inner = self.root / "sub"
        inner.mkdir()
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr), mock.patch.object(app, "run_apply", return_value=0):
            result = app.main([str(self.root), str(inner)])

        self.assertEqual(result, 0)
        # L'avertissement est visible sur stderr et nomme le chemin ignoré.
        self.assertIn("Skipped nested target", stderr.getvalue())
        self.assertIn(str(inner), stderr.getvalue())

    def test_cli_deduplicates_multiple_targets(self) -> None:
        root_a = self.root / "a"
        root_b = self.root / "b"
        root_a.mkdir()
        root_b.mkdir()
        content = b"cli multi-target" * 4096
        asset_a = root_a / "asset.bin"
        asset_b = root_b / "asset.bin"
        write_independent(asset_a, content)
        write_independent(asset_b, content)

        applied = subprocess.run(
            [sys.executable, str(PROJECT / "apfs_dedupe.py"), str(root_a), str(root_b)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(app.clone_id(asset_a), app.clone_id(asset_b))
        self.assertEqual(asset_a.lstat().st_nlink, 1)
        self.assertEqual(asset_b.lstat().st_nlink, 1)
        # Le journal d'état par défaut se crée sous le premier chemin puis est nettoyé.
        self.assertFalse((root_a / app.DEFAULT_STATE_DIRECTORY).exists())

    def test_docker_bind_mount_keeps_backup_unchanged(self) -> None:
        image = os.environ.get("APFS_DEDUPE_DOCKER_IMAGE")
        if not image:
            self.skipTest("APFS_DEDUPE_DOCKER_IMAGE non défini")
        configured_root = os.environ.get("APFS_DEDUPE_DOCKER_TEST_ROOT")
        docker_root = self.root
        if configured_root:
            docker_root = Path(configured_root).resolve() / f"case-docker-{uuid.uuid4().hex}"
            docker_root.mkdir(parents=True)
        try:
            docker_state = docker_root / "state"
            source = docker_root / "backup"
            target = docker_root / "work"
            original = b"container baseline" * 4096
            write_independent(source, original)
            write_independent(target, original)
            simulated_snapshot = self.metadata_with_simulated_added_provenance(source, target)
            with mock.patch.object(app, "metadata_snapshot", side_effect=simulated_snapshot):
                self.assertTrue(self.replace_at(docker_root, docker_state, source, target))
            check = subprocess.run(
                ["docker", "version", "--format", "{{.Server.Version}}"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=30,
            )
            if check.returncode:
                self.fail(f"Docker indisponible : {check.stderr}")
            mount = f"type=bind,src={docker_root},dst=/work"
            edited = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--entrypoint",
                    "sh",
                    "--mount",
                    mount,
                    image,
                    "-ec",
                    "printf container-change > /work/work",
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=90,
            )
            self.assertEqual(edited.returncode, 0, edited.stderr)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(target.read_bytes(), b"container-change")

            deleted = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--entrypoint",
                    "sh",
                    "--mount",
                    mount,
                    image,
                    "-ec",
                    "rm /work/work",
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=90,
            )
            self.assertEqual(deleted.returncode, 0, deleted.stderr)
            self.assertFalse(target.exists())
            self.assertEqual(source.read_bytes(), original)

            readonly = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--entrypoint",
                    "sh",
                    "--mount",
                    f"type=bind,src={docker_root},dst=/readonly,readonly",
                    image,
                    "-ec",
                    "touch /readonly/must-not-exist",
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=90,
            )
            self.assertNotEqual(readonly.returncode, 0)
            self.assertFalse((docker_root / "must-not-exist").exists())
        finally:
            if configured_root:
                shutil.rmtree(docker_root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
