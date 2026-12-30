# SPDX-License-Identifier: GPL-3.0-only
import importlib.util
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('engine_install', ROOT / 'install.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
RELEASE = json.loads((ROOT / 'release.json').read_text())
PIN = RELEASE['sources']['1.10.0']
REVISION = RELEASE['renderer_revision']
VERSION = f'cosmic-comp 1.0.0 (git commit {PIN}-forge-r{REVISION})'
PACKAGES = {name: name + ' 1:1.10.0-1' for name in installer.PACKAGES}


class EngineInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='forge renderer ')
        self.addCleanup(self.temporary.cleanup)
        self.prefix = Path(self.temporary.name)
        self.binary = self.prefix / 'new-engine'
        self.binary.write_bytes(b'\x7fELFcosmic-forge-engine-v1')
        self.launcher = self.prefix / 'bin/cosmic-comp'
        self.record = self.prefix / 'state/cosmic-forge/engine-installation.json'
        self.system = self.prefix / 'system-cosmic-comp'
        self.system.write_bytes(b'\x7fELForiginal-system-compositor')
        self.system.chmod(0o755)
        self.enterContext(patch('recovery.SYSTEM_COMPOSITOR', self.system))
        self.enterContext(patch.object(installer, 'package_manager', return_value='pacman'))
        # Login-shell integration is exercised with real private profiles in test_login_path.py.
        self.enterContext(patch.object(installer, 'prepare_login_path', side_effect=lambda *a, **kw: ({}, [], None)))

    def install(self):
        with patch.object(installer.subprocess, 'check_output', return_value=VERSION):
            installer.install(self.binary, PACKAGES, '1.10.0', self.prefix)

    def legacy(self):
        self.launcher.parent.mkdir(parents=True, exist_ok=True)
        original = b'#!/bin/sh\n# Managed by cosmic-crystal\nexec /old/cosmic-comp "$@"\n'
        self.launcher.write_bytes(original)
        self.launcher.chmod(0o755)
        path = self.prefix / 'state/cosmic-crystal/installation.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'shims': {'cosmic-comp': original.decode()}}))
        return original, path, path.read_bytes()

    def test_restore_selects_original_system_instead_of_previous_crystal(self):
        original, legacy_record, legacy_bytes = self.legacy()
        settings = self.prefix / 'bin/cosmic-settings'
        settings.write_text('custom Settings launcher')
        self.install()
        self.install()
        text = self.launcher.read_text()
        self.assertIn('COSMIC_FORGE_DISABLE', text)
        self.assertIn('pacman -Q cosmic-comp', text)
        self.assertIn('cosmic-comp 1:1.10.0-1', text)
        installer.restore(self.prefix)
        self.assertFalse(self.launcher.exists())
        recovery = self.prefix / 'state/cosmic-forge/engine-previous-compositor'
        self.assertEqual(recovery.read_bytes(), original)
        self.assertEqual(settings.read_text(), 'custom Settings launcher')
        self.assertEqual(legacy_record.read_bytes(), legacy_bytes)
        self.assertFalse(self.record.exists())

    def test_restore_handles_legacy_launcher_without_a_forge_record(self):
        _, record, original = self.legacy()
        installer.restore(self.prefix)
        self.assertFalse(self.launcher.exists())
        self.assertEqual(record.read_bytes(), original)

    def test_restore_already_original_leaves_system_binary_untouched(self):
        before = self.system.read_bytes(), self.system.stat().st_mtime_ns
        with patch.object(installer, 'atomic', side_effect=AssertionError('must not reinstall')):
            installer.restore(self.prefix)
        self.assertEqual((self.system.read_bytes(), self.system.stat().st_mtime_ns), before)
        self.assertFalse(self.launcher.exists())

    def test_unavailable_system_compositor_preserves_active_installation(self):
        self.install()
        before = {p: p.read_bytes() for p in [self.launcher, self.record]}
        self.system.unlink()
        with self.assertRaises(RuntimeError):
            installer.restore(self.prefix)
        for data, mode in [(b'\x7fELFstock', 0o600), (b'#!/bin/sh\n', 0o755)]:
            self.system.write_bytes(data)
            self.system.chmod(mode)
            with self.assertRaises(RuntimeError):
                installer.restore(self.prefix)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_restore_failure_rolls_back_the_launcher_and_preserves_recovery(self):
        original, _, _ = self.legacy()
        self.install()
        self.launcher.chmod(0o700)
        before = {p: p.read_bytes() for p in [self.launcher, self.record]}
        unlink = Path.unlink
        def fail_record(path, *args, **kwargs):
            if path == self.record:
                raise OSError('simulated disk failure')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_record):
            with self.assertRaises(OSError):
                installer.restore(self.prefix)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(self.launcher.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.prefix / 'state/cosmic-forge/engine-previous-compositor').read_bytes(), original)

    def test_fresh_install_restore_removes_only_the_managed_launcher(self):
        self.install()
        self.assertTrue(self.launcher.exists())
        installer.restore(self.prefix)
        self.assertFalse(self.launcher.exists())

    def test_same_renderer_skips_build_and_preserves_installed_files(self):
        self.install()
        record = json.loads(self.record.read_text())
        self.assertEqual(record['renderer_revision'], REVISION)
        self.record.write_text(json.dumps(record))
        binary = Path(record['destination']) / 'cosmic-comp'
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in [self.launcher, self.record, binary]}
        output = io.StringIO()
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(self.prefix)]), \
             patch.object(installer, 'installed_packages', return_value=(PACKAGES, '1.10.0')), \
             patch.object(installer.subprocess, 'check_output', return_value=VERSION), \
             patch.object(installer.subprocess, 'run', side_effect=AssertionError('must not build')), \
             patch.object(installer, 'atomic', side_effect=AssertionError('must not reinstall')), \
             contextlib.redirect_stdout(output):
            installer.main()
        self.assertIn('FORGE_PROGRESS:already_installed', output.getvalue())
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}, before)

    def test_tagged_install_updates_a_different_binary_with_the_same_revision(self):
        self.install()
        previous = json.loads(self.record.read_text())
        candidate = self.binary.with_name('patched-engine')
        candidate.write_bytes(self.binary.read_bytes() + b'-patched')
        tag = 'engine-v0.6.5'
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(self.prefix), '--release-tag', tag]), \
             patch.object(installer, 'installed_packages', return_value=(PACKAGES, '1.10.0')), \
             patch.object(installer, 'obtain', return_value=candidate) as obtain, \
             patch.object(installer.subprocess, 'check_output', return_value=VERSION):
            installer.main()
        obtain.assert_called_once_with('1.10.0', RELEASE, tag, self.prefix)
        installed = json.loads(self.record.read_text())
        self.assertEqual(installed['binary_sha256'], installer.digest(candidate.read_bytes()))
        self.assertEqual(installed['previous'], previous['previous'])

    def test_explicit_source_build_runs_with_an_engine_already_installed(self):
        self.install()
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(self.prefix), '--build']), \
             patch.object(installer, 'installed_packages', return_value=(PACKAGES, '1.10.0')), \
             patch.object(installer.subprocess, 'check_output', return_value=VERSION), \
             patch.object(installer.subprocess, 'run') as run, \
             patch.object(installer, 'install') as install:
            installer.main()
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(install.call_args.args[0], Path(command[command.index('--output') + 1]))

    def test_source_build_selects_a_new_checkout_when_the_patch_changes(self):
        _, inputs = installer.source_inputs('1.10.0', RELEASE)
        patches = inputs['cosmic_patches']
        changed = dict(inputs, cosmic_patches=[[patches[0][0], 'changed'], *patches[1:]])
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(self.prefix), '--build']), \
             patch.object(installer, 'installed_packages', return_value=(PACKAGES, '1.10.0')), \
             patch.object(installer, 'source_inputs', side_effect=[([], inputs), ([], changed)]), \
             patch.object(installer, 'install'), patch.object(installer.subprocess, 'run') as run:
            installer.main()
            installer.main()
        work = [Path(call.args[0][call.args[0].index('--work-dir') + 1]) for call in run.call_args_list]
        self.assertEqual(len(work), 2)
        self.assertEqual(work[0].parent, work[1].parent)
        self.assertNotEqual(work[0], work[1])
        outputs = [Path(call.args[0][call.args[0].index('--output') + 1]) for call in run.call_args_list]
        self.assertNotEqual(outputs[0], outputs[1])

    def test_patch_order_changes_the_source_fingerprint(self):
        series = RELEASE['patch_series']
        applicable = [entry for entry in series['cosmic-comp']
                      if 'versions' not in entry or '1.12.0' in entry['versions']]
        first, second, *rest = applicable
        reordered = dict(RELEASE, patch_series=dict(series, **{'cosmic-comp': [second, first, *rest]}))
        _, original = installer.source_inputs('1.12.0', RELEASE)
        _, changed = installer.source_inputs('1.12.0', reordered)
        self.assertNotEqual(original, changed)


    def test_different_revision_or_packages_do_not_skip_installation(self):
        self.install()
        record = json.loads(self.record.read_text())
        with patch.object(installer.subprocess, 'check_output', return_value=VERSION):
            self.assertTrue(installer.already_installed(record, PACKAGES, '1.10.0', self.prefix))
        record['renderer_revision'] = 0
        self.assertFalse(installer.already_installed(record, PACKAGES, '1.10.0', self.prefix))
        record['renderer_revision'] = REVISION
        updated = dict(PACKAGES, **{'cosmic-comp': 'cosmic-comp 1:1.10.0-2'})
        self.assertFalse(installer.already_installed(record, updated, '1.10.0', self.prefix))
        self.assertFalse(installer.already_installed(record, PACKAGES, '1.11.0', self.prefix))

    def test_initial_revision_one_record_needs_the_generic_renderer_update(self):
        self.install()
        record = json.loads(self.record.read_text())
        record.pop('renderer_revision')
        with patch.object(installer.subprocess, 'check_output', return_value=VERSION):
            self.assertEqual(installer.already_installed(record, PACKAGES, '1.10.0', self.prefix), REVISION == 1)

    def test_wrong_binary_revision_is_neither_installed_nor_reused(self):
        self.install()
        record = json.loads(self.record.read_text())
        before = {path: path.read_bytes() for path in [self.launcher, self.record]}
        for revision in [PIN, PIN + '-forge-r1', PIN + f'-forge-r{REVISION}0',
                         PIN + f'-forge-r{REVISION}-dirty', RELEASE['sources']['1.11.0'] + f'-forge-r{REVISION}']:
            with self.subTest(revision=revision), \
                 patch.object(installer.subprocess, 'check_output', return_value=f'cosmic-comp 1.0.0 (git commit {revision})'):
                self.assertFalse(installer.already_installed(record, PACKAGES, '1.10.0', self.prefix))
                with self.assertRaisesRegex(RuntimeError, 'revision'):
                    installer.install(self.binary, PACKAGES, '1.10.0', self.prefix)
                self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_default_install_downloads_and_build_is_an_explicit_action(self):
        for build in (False, True):
            args = ['install.py', '--prefix', str(self.prefix)] + (['--build'] if build else [])
            with patch.object(sys, 'argv', args), \
                 patch.object(installer, 'installed_packages', return_value=(PACKAGES, '1.10.0')), \
                 patch.object(installer, 'obtain', return_value=self.binary) as obtain, \
                 patch.object(installer, 'install') as install, \
                 patch.object(installer.subprocess, 'run') as run:
                installer.main()
                install.assert_called_once()
                self.assertEqual(obtain.call_count, 0 if build else 1)
                self.assertEqual(run.call_count, 1 if build else 0)
                if build:
                    self.assertIn('--target-dir', run.call_args.args[0])

    def test_package_change_during_download_preserves_the_active_launcher(self):
        original, _, _ = self.legacy()
        changed = dict(PACKAGES, **{'cosmic-comp': 'cosmic-comp 1:1.10.0-2'})
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(self.prefix)]), \
             patch.object(installer, 'installed_packages', side_effect=[(PACKAGES, '1.10.0'), (changed, '1.10.0')]), \
             patch.object(installer, 'obtain', return_value=self.binary):
            with self.assertRaises(RuntimeError):
                installer.main()
        self.assertEqual(self.launcher.read_bytes(), original)
        self.assertFalse(self.record.exists())

    def test_rpm_and_dpkg_launch_guards_preserve_their_query_formats(self):
        for manager in ['rpm', 'dpkg-query']:
            self.launcher.unlink(missing_ok=True)
            self.record.unlink(missing_ok=True)
            with patch.object(installer, 'package_manager', return_value=manager):
                self.install()
            text = self.launcher.read_text()
            self.assertIn(manager, text)
            if manager == 'rpm':
                self.assertIn('%{EPOCHNUM}', text)
            else:
                self.assertIn('${db:Status-Status}', text)

    def test_native_launch_guards_fall_back_after_package_changes(self):
        import subprocess
        self.system.write_text('#!/bin/sh\necho SYSTEM\n')
        for manager, version in [('pacman', '1:1.10.0-1'), ('rpm', '0:1.10.0-2.fc43'),
                                 ('dpkg-query', '1.10.0-1pop1 installed')]:
            prefix = self.prefix / manager
            launcher = prefix / 'bin/cosmic-comp'
            launcher.parent.mkdir(parents=True)
            previous = '#!/bin/sh\necho ORIGINAL\n'
            launcher.write_text(previous)
            launcher.chmod(0o755)
            legacy = prefix / 'state/cosmic-crystal/installation.json'
            legacy.parent.mkdir(parents=True)
            legacy.write_text(json.dumps({'shims': {'cosmic-comp': previous}}))
            packages = {name: name + ' ' + version for name in installer.PACKAGES}
            with patch.object(installer, 'package_manager', return_value=manager), \
                 patch.object(installer.subprocess, 'check_output', return_value=VERSION):
                installer.install(self.binary, packages, '1.10.0', prefix)
            record = json.loads((prefix / 'state/cosmic-forge/engine-installation.json').read_text())
            # A shell fixture stands in for the installed executable while checking shell guards.
            executable = Path(record['destination']) / 'cosmic-comp'
            executable.write_text('#!/bin/sh\necho FORGE\n')
            values = prefix / 'packages.json'
            values.write_text(json.dumps(packages))
            query = prefix / 'bin' / manager
            query.write_text('#!/usr/bin/python3\nimport json,sys\nfrom pathlib import Path\n'
                             'print(json.loads(Path(' + repr(str(values)) + ').read_text())[sys.argv[-1]])\n')
            query.chmod(0o755)
            environment = dict(os.environ, PATH=str(prefix / 'bin') + ':' + os.environ['PATH'])
            self.assertEqual(subprocess.check_output([str(launcher)], env=environment, text=True).strip(), 'FORGE')
            disabled = dict(environment, COSMIC_FORGE_DISABLE='1')
            self.assertEqual(subprocess.check_output([str(launcher)], env=disabled, text=True).strip(), 'SYSTEM')
            for name in ['cosmic-settings', 'cosmic-panel', 'cosmic-greeter']:
                packages[name] = name + ' updated'
            values.write_text(json.dumps(packages))
            self.assertEqual(subprocess.check_output([str(launcher)], env=environment, text=True).strip(), 'FORGE')
            packages['cosmic-comp'] += '.updated'
            values.write_text(json.dumps(packages))
            self.assertEqual(subprocess.check_output([str(launcher)], env=environment, text=True).strip(), 'SYSTEM')

    def test_previous_launcher_revision_is_upgraded_without_replacing_the_binary(self):
        original, _, _ = self.legacy()
        self.install()
        record = json.loads(self.record.read_text())
        record.pop('launcher_revision')
        self.record.write_text(json.dumps(record))
        binary = Path(record['destination']) / 'cosmic-comp'
        before = binary.read_bytes(), binary.stat().st_mtime_ns
        with patch.object(installer.subprocess, 'check_output', return_value=VERSION):
            self.assertFalse(installer.already_installed(record, PACKAGES, '1.10.0', self.prefix))
        self.install()
        self.assertEqual((binary.read_bytes(), binary.stat().st_mtime_ns), before)
        self.assertEqual(json.loads(self.record.read_text())['launcher_revision'], installer.LAUNCHER_REVISION)
        self.assertEqual((self.prefix / 'state/cosmic-forge/engine-previous-compositor').read_bytes(), original)

    def test_previous_package_guards_are_repaired_without_download_or_rebuild(self):
        original, _, _ = self.legacy()
        previous_packages = {name: name + ' 1:1.10.0-1' for name in
                             ['cosmic-comp', 'cosmic-settings', 'cosmic-panel', 'cosmic-greeter']}
        with patch.object(installer.subprocess, 'check_output', return_value=VERSION):
            installer.install(self.binary, previous_packages, '1.10.0', self.prefix)
        previous_record = json.loads(self.record.read_text())
        binary = Path(previous_record['destination']) / 'cosmic-comp'
        before = binary.read_bytes(), binary.stat().st_mtime_ns
        compositor = {'cosmic-comp': previous_packages['cosmic-comp']}
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(self.prefix)]), \
             patch.object(installer, 'installed_packages', return_value=(compositor, '1.10.0')), \
             patch.object(installer.subprocess, 'check_output', return_value=VERSION), \
             patch.object(installer, 'obtain', side_effect=AssertionError('must not download')), \
             patch.object(installer.subprocess, 'run', side_effect=AssertionError('must not build')):
            installer.main()
        record = json.loads(self.record.read_text())
        self.assertEqual(record['packages'], compositor)
        self.assertEqual(record['previous'], previous_record['previous'])
        self.assertEqual((binary.read_bytes(), binary.stat().st_mtime_ns), before)
        self.assertEqual((self.prefix / 'state/cosmic-forge/engine-previous-compositor').read_bytes(), original)
        for name in ['cosmic-settings', 'cosmic-panel', 'cosmic-greeter']:
            self.assertNotIn(name, self.launcher.read_text())

    def test_missing_prebuilt_never_starts_an_implicit_source_build(self):
        previous, _, _ = self.legacy()
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(self.prefix)]), \
             patch.object(installer, 'installed_packages', return_value=(PACKAGES, '1.10.0')), \
             patch.object(installer, 'obtain', side_effect=RuntimeError('No prebuilt asset; use Build compositor')), \
             patch.object(installer.subprocess, 'run', side_effect=AssertionError('Must not build')):
            with self.assertRaises(RuntimeError):
                installer.main()
        self.assertEqual(self.launcher.read_bytes(), previous)
        self.assertFalse(self.record.exists())

    def test_missing_or_changed_renderer_is_not_reported_as_installed(self):
        self.install()
        record = json.loads(self.record.read_text())
        binary = Path(record['destination']) / 'cosmic-comp'
        binary.unlink()
        self.assertFalse(installer.already_installed(record, PACKAGES, '1.10.0', self.prefix))
        binary.write_text('modified')
        with self.assertRaises(RuntimeError):
            installer.already_installed(record, PACKAGES, '1.10.0', self.prefix)

    def test_unowned_and_modified_launchers_are_preserved(self):
        self.launcher.parent.mkdir()
        self.launcher.write_text('user launcher')
        with self.assertRaises(RuntimeError):
            self.install()
        with self.assertRaises(RuntimeError):
            installer.restore(self.prefix)
        self.launcher.unlink()
        self.install()
        self.launcher.write_text('modified by user')
        with self.assertRaises(RuntimeError):
            self.install()
        with self.assertRaises(RuntimeError):
            installer.restore(self.prefix)
        self.assertEqual(self.launcher.read_text(), 'modified by user')

    def test_record_write_failure_restores_the_launcher_and_allows_retry(self):
        original, _, _ = self.legacy()
        self.launcher.chmod(0o700)
        atomic = installer.atomic
        def fail_record(path, data, mode=0o600):
            if path == self.record:
                raise OSError('simulated disk failure')
            atomic(path, data, mode)
        with patch.object(installer, 'atomic', side_effect=fail_record):
            with self.assertRaises(OSError):
                self.install()
        self.assertEqual(self.launcher.read_bytes(), original)
        self.assertEqual(self.launcher.stat().st_mode & 0o777, 0o700)
        self.assertFalse(self.record.exists())
        self.install()
        installer.restore(self.prefix)
        self.assertFalse(self.launcher.exists())
        self.assertEqual((self.prefix / 'state/cosmic-forge/engine-previous-compositor').read_bytes(), original)

    def test_rejects_non_abi_binaries_and_launcher_symlinks(self):
        self.binary.write_bytes(b'\x7fELFold compositor')
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertFalse(self.launcher.exists())
        self.launcher.parent.mkdir()
        self.launcher.symlink_to(self.prefix / 'missing')
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertTrue(self.launcher.is_symlink())

    def test_modified_versioned_binary_is_preserved(self):
        self.install()
        record = json.loads(self.record.read_text())
        binary = Path(record['destination']) / 'cosmic-comp'
        binary.write_text('modified')
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertEqual(binary.read_text(), 'modified')
