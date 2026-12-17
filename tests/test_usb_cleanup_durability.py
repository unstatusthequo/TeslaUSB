"""Boot and web cleanup must agree across interrupted settings changes."""
import json
import os
import time
from pathlib import Path

import pytest
import yaml

import config
from helpers import session
from services.cleanup_service import CleanupService, migrate_legacy_cleanup_config


@pytest.fixture
def usb(tmp_path, monkeypatch):
    monkeypatch.setattr(session, 'RECORD', tmp_path / 'session')
    monkeypatch.setattr(session, 'SYNCED', tmp_path / 'synced')
    monkeypatch.setattr(config, 'MAPPING_ENABLED', False)
    clip = tmp_path / 'part1/TeslaCam/SavedClips/event/front.mp4'
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b'original')
    old = time.time() - 30 * 86400
    os.utime(clip, (old, old))
    (tmp_path / 'config.yaml').write_text('cleanup: {}\n')
    return clip


def legacy(root, *, boot=True, age=True):
    path = root / 'cleanup_config.json'
    path.write_text(json.dumps({'SavedClips': {
        'enabled': boot, 'age_based': {'days': 7, 'enabled': age},
    }}))
    return path


def migrate(root):
    return migrate_legacy_cleanup_config(str(root), str(root / 'config.yaml'))


def run(root):
    service = CleanupService(root)
    plan = service.calculate_cleanup_plan(root / 'part1', respect_enabled_flag=True)
    return service.execute_cleanup(plan)['deleted_count']


@pytest.mark.parametrize('synced', [False, True])
def test_disabled_yaml_wins_before_and_after_retirement_collision(tmp_path, usb, synced):
    if synced:
        session.SYNCED.touch()
    path = tmp_path / 'config.yaml'
    path.write_text('cleanup: {policies: {SavedClips: {enabled: false, retention_days: 7}}}\n')
    old = legacy(tmp_path)
    backup = old.with_suffix('.json.migrated')
    backup.write_bytes(b'earlier backup')
    original = old.read_bytes()
    if synced:
        assert run(tmp_path) == 0
    migrate(tmp_path)
    assert run(tmp_path) == 0
    assert usb.read_bytes() == b'original'
    assert backup.read_bytes() == b'earlier backup'
    assert not old.exists()
    assert (tmp_path / 'cleanup_config.json.migrated.1').read_bytes() == original
    assert not yaml.safe_load(path.read_text())['cleanup']['policies']['SavedClips']['enabled']


@pytest.mark.parametrize('boot,age,synced,count', [
    (True, True, True, 1), (True, True, False, 0),
    (False, True, True, 0), (True, False, True, 0),
])
def test_only_migrated_explicit_age_rule_with_trusted_clock(tmp_path, usb, boot, age, synced, count):
    legacy(tmp_path, boot=boot, age=age)
    assert migrate(tmp_path)['migrated']
    if synced:
        session.SYNCED.touch()
    assert run(tmp_path) == count
    assert usb.exists() == (count == 0)
    assert run(tmp_path) == 0


def test_legacy_before_publication_cannot_delete(tmp_path, usb, synchronized_clock):
    legacy(tmp_path)
    assert run(tmp_path) == 0
    assert usb.read_bytes() == b'original'


@pytest.mark.parametrize('change', ['disable', 'missing', 'days', 'unreadable', 'replace', 'clock', 'jump'])
def test_recheck_before_actual_deletion(tmp_path, usb, synchronized_clock, monkeypatch, change):
    legacy(tmp_path)
    assert migrate(tmp_path)['migrated']
    service = CleanupService(tmp_path)
    plan = service.calculate_cleanup_plan(tmp_path / 'part1', respect_enabled_flag=True)
    assert plan['total_count'] == 1
    path = tmp_path / 'config.yaml'
    cfg = yaml.safe_load(path.read_text())
    policies = cfg['cleanup']['policies']
    if change == 'clock':
        session.SYNCED.unlink()
    elif change == 'jump':
        now = time.time()
        monkeypatch.setattr(time, 'time', lambda: now + 600)
    elif change == 'replace':
        usb.unlink()
        usb.write_bytes(b'new recording')
    elif change == 'unreadable':
        path.write_text('cleanup: [')
    else:
        if change == 'disable':
            policies['SavedClips']['enabled'] = False
        elif change == 'days':
            policies['SavedClips']['retention_days'] = 90
        else:
            policies.clear()
        path.write_text(yaml.safe_dump(cfg))
    result = service.execute_cleanup(plan)
    assert result['deleted_count'] == 0
    assert usb.read_bytes() == (b'new recording' if change == 'replace' else b'original')


@pytest.mark.parametrize('fault', ['publish', 'validation', 'sync', 'retire'])
def test_failed_migration_waits_for_verified_retry(tmp_path, usb, synchronized_clock, monkeypatch, fault):
    from services import cleanup_service
    import subprocess

    source = legacy(tmp_path)
    raw = source.read_bytes()
    replace = os.replace
    unlink = Path.unlink

    def fail(*args, **kwargs):
        raise OSError('injected failure')

    def publish(src, dst):
        if dst == tmp_path / 'config.yaml':
            fail()
        replace(src, dst)

    def cut(path, **kwargs):
        if path == source:
            raise SystemExit
        return unlink(path, **kwargs)

    with monkeypatch.context() as patch:
        if fault == 'publish':
            patch.setattr(os, 'replace', publish)
        elif fault == 'validation':
            patch.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0, b'{}'))
        elif fault == 'sync':
            patch.setattr(cleanup_service, 'sync_directory', fail)
        else:
            patch.setattr(Path, 'unlink', cut)
        if fault == 'retire':
            with pytest.raises(SystemExit):
                migrate(tmp_path)
        else:
            assert not migrate(tmp_path)['migrated']
    assert source.read_bytes() == raw
    assert run(tmp_path) == 0
    migrate(tmp_path)
    assert source.with_suffix('.json.migrated').read_bytes() == raw
    assert run(tmp_path) == 1


@pytest.mark.parametrize('policies', [{}, {'SavedClips': {'enabled': True, 'retention_days': 7}}])
def test_prior_yaml_is_not_boot_consent(tmp_path, usb, synchronized_clock, policies):
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump({'cleanup': {'policies': policies}}))
    legacy(tmp_path)
    migrate(tmp_path)
    assert run(tmp_path) == 0
    assert usb.exists()


@pytest.mark.parametrize('invalid', [
    '{"enabled": "false", "age_based": {"enabled": true, "days": 1}}',
    '{"enabled": false, "enabled": true, "age_based": {"enabled": true, "days": 1}}',
    '{"enabled": true, "age_based": {"enabled": "true", "days": 1}}',
    '{"enabled": true, "age_based": {"enabled": true, "days": true}}',
    '{"enabled": true, "age_based": {"days": 1}}',
])
def test_ambiguous_legacy_input(tmp_path, usb, synchronized_clock, invalid):
    (tmp_path / 'cleanup_config.json').write_text('{"SavedClips":' + invalid + '}')
    migrate(tmp_path)
    assert run(tmp_path) == 0
    assert usb.exists()


def test_count_only_does_not_enable_age(tmp_path, usb):
    other = usb.with_name('other.mp4')
    other.write_bytes(b'newer')
    stamp = time.time() - 20 * 86400
    os.utime(other, (stamp, stamp))
    source = legacy(tmp_path, age=False)
    rules = json.loads(source.read_text())
    rules['SavedClips']['count_based'] = {'enabled': True, 'max_videos': 1}
    source.write_text(json.dumps(rules))
    assert migrate(tmp_path)['migrated']
    assert run(tmp_path) == 1
    session.SYNCED.touch()
    assert run(tmp_path) == 0
    assert not usb.exists()
    assert other.read_bytes() == b'newer'


def test_settings_publish_yaml_and_preserve_archive(tmp_path, usb, synchronized_clock, monkeypatch):
    from flask import Flask
    from blueprints import cleanup
    path = tmp_path / 'config.yaml'
    archive = {'enabled': True, 'retention_days': 75}
    path.write_text(yaml.safe_dump({'cleanup': {'policies': {'ArchivedClips': archive}}}))
    app = Flask(__name__)
    app.secret_key = 'fixture'
    app.register_blueprint(cleanup.cleanup_bp)
    monkeypatch.setattr(cleanup, 'GADGET_DIR', str(tmp_path))
    monkeypatch.setattr(cleanup, 'IMG_CAM_PATH', str(usb))
    monkeypatch.setattr(cleanup, 'get_mount_path', lambda _: tmp_path / 'part1')
    response = app.test_client().post('/cleanup/settings', data={
        'SavedClips_enabled': 'on', 'SavedClips_age_enabled': 'on', 'SavedClips_age_days': '7',
    })
    assert response.status_code == 302
    assert not (tmp_path / 'cleanup_config.json').exists()
    assert yaml.safe_load(path.read_text())['cleanup']['policies']['ArchivedClips'] == archive
    assert run(tmp_path) == 1


@pytest.mark.parametrize('flag', ['yes', 'false, enabled: true', '1', '"true"'])
def test_reject_ambiguous_yaml_switches(tmp_path, usb, synchronized_clock, flag):
    legacy(tmp_path)
    assert migrate(tmp_path)['migrated']
    path = tmp_path / 'config.yaml'
    data = yaml.safe_load(path.read_text())
    raw = yaml.safe_dump(data, default_flow_style=True, width=4096)
    path.write_text(raw.replace('enabled: true', 'enabled: ' + flag, 1))
    assert run(tmp_path) == 0
    assert usb.exists()


def test_manual_preview_and_boot_have_different_permissions(tmp_path, usb, synchronized_clock):
    recent = usb.parents[2] / 'RecentClips'
    recent.mkdir()
    clip = usb.rename(recent / usb.name)
    service = CleanupService(tmp_path)
    assert service.save_policies({
        'RecentClips': {'enabled': False, 'age_based': {'enabled': True, 'days': 7}},
    })
    assert run(tmp_path) == 0
    plan = service.calculate_cleanup_plan(tmp_path / 'part1')
    assert service.execute_cleanup(plan, dry_run=True)['deleted_count'] == 1
    assert clip.exists()
    assert service.execute_cleanup(plan)['deleted_count'] == 1
    assert not clip.exists()


def test_boot_entry_point_uses_published_rules(tmp_path, usb, synchronized_clock, monkeypatch):
    import sys
    monkeypatch.syspath_prepend(str(Path(config.__file__).parents[1]))
    import run_boot_cleanup as boot

    monkeypatch.setattr(boot, 'GADGET_DIR', str(tmp_path))
    (tmp_path / 'cam.img').touch()
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump({
        'installation': {'mount_dir': str(tmp_path)}, 'disk_images': {'cam_name': 'cam.img'},
    }))
    monkeypatch.setattr(sys, 'argv', ['run_boot_cleanup.py', '--check'])
    legacy(tmp_path)
    assert boot.main() == 1
    assert migrate(tmp_path)['migrated']
    assert boot.main() == 0
    assert usb.exists()
    monkeypatch.setattr(sys, 'argv', ['run_boot_cleanup.py'])
    assert boot.main() != 0
    assert usb.read_bytes() == b'original'


def test_backup_exhaustion_preserves_all_versions(tmp_path, usb, synchronized_clock):
    source = legacy(tmp_path)
    for index in range(10):
        suffix = '.migrated' if index == 0 else f'.migrated.{index}'
        (tmp_path / (source.name + suffix)).write_text(str(index))
    before = {p: p.read_bytes() for p in tmp_path.glob('cleanup_config.json*')}
    for _ in range(2):
        assert not migrate(tmp_path)['migrated']
        assert run(tmp_path) == 0
    assert {p: p.read_bytes() for p in tmp_path.glob('cleanup_config.json*')} == before
    assert usb.exists()


def test_verified_rule_still_protects_recent_and_conflict_clips(tmp_path, usb, synchronized_clock):
    legacy(tmp_path)
    assert migrate(tmp_path)['migrated']
    recent = usb.with_name('recent.mp4')
    recent.write_bytes(b'current')
    protected = usb.parent / '.conflicts' / 'other.mp4'
    protected.parent.mkdir()
    protected.write_bytes(b'protected')
    os.utime(protected, (usb.stat().st_mtime, usb.stat().st_mtime))
    assert run(tmp_path) == 1
    assert not usb.exists()
    assert recent.exists() and protected.exists()


@pytest.mark.parametrize('wrapper', ['boot_deferred_tasks.sh', 'boot_present_with_cleanup.sh'])
@pytest.mark.parametrize('check,execution', [(1, None), (2, None), (0, 0), (0, 2)])
def test_boot_wrappers_report_result_without_mounting(tmp_path, wrapper, check, execution):
    import subprocess

    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    (scripts / 'config.sh').write_text(
        'GADGET_DIR=$PWD\nMNT_DIR=$PWD\nIMG_CAM=cam\nIMG_LIGHTSHOW=light\n'
    )
    source = (Path(config.__file__).parents[1] / wrapper).read_text()
    (scripts / wrapper).write_text(source.replace('/usr/bin/python3', '"$GADGET_DIR/python"'))
    for path, body in {
        tmp_path / 'python': f'if [[ $2 == --check ]]; then exit {check}; fi\necho ran >> actions\nexit {execution or 0}',
        scripts / 'present_usb.sh': 'echo presented >> actions',
        tmp_path / 'sudo': 'echo sudo >> actions; exit 1',
        tmp_path / 'sync': 'echo sync >> actions',
        tmp_path / 'sleep': 'exit 0',
    }.items():
        path.write_text('#!/bin/bash\n' + body + '\n')
        path.chmod(0o755)
    actions = tmp_path / 'actions'
    actions.touch()
    result = subprocess.run(
        ['bash', scripts / wrapper], cwd=tmp_path, text=True, capture_output=True, timeout=10,
        env={**os.environ, 'PATH': f"{tmp_path}:{os.environ['PATH']}"},
    )
    expected = [] if execution is None else ['ran']
    if wrapper == 'boot_present_with_cleanup.sh':
        expected.append('presented')
    assert actions.read_text().splitlines() == expected
    assert result.returncode == 0
    if check == 2 or execution == 2:
        assert 'cleanup' in result.stderr.lower()
        assert 'cleanup complete' not in result.stdout.lower()


@pytest.fixture
def camera(tmp_path, usb, synchronized_clock, monkeypatch):
    """Give the real boot command a synthetic Linux mount and a valid age rule."""
    import sys
    from helpers import camera_mount

    monkeypatch.syspath_prepend(str(Path(config.__file__).parents[1]))
    import run_boot_cleanup as boot

    monkeypatch.setattr(boot, 'GADGET_DIR', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['run_boot_cleanup.py'])
    image = tmp_path / 'cam.img'
    image.write_bytes(b'camera image')
    cfg = {'installation': {'mount_dir': str(tmp_path)}, 'disk_images': {'cam_name': image.name}}
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump(cfg))
    legacy(tmp_path)
    assert migrate(tmp_path)['migrated']

    proc, sysfs = tmp_path / 'proc', tmp_path / 'sys'
    monkeypatch.setattr(camera_mount, '_PROC', proc)
    monkeypatch.setattr(camera_mount, '_SYS', sysfs)
    (proc / 'self/ns').mkdir(parents=True)
    (proc / '1/ns').mkdir(parents=True)
    (proc / '1/ns/mnt').touch()
    os.link(proc / '1/ns/mnt', proc / 'self/ns/mnt')
    (sysfs / 'kernel/config/usb_gadget').mkdir(parents=True)
    (sysfs / 'module').mkdir()
    part = tmp_path / 'part1'
    mount = f'36 25 7:2 / {part} rw,nosuid - exfat /dev/loop2 rw,uid=1000\n'
    (proc / 'self/mountinfo').write_text(
        '30 25 0:7 / /sys/kernel/config rw - configfs none rw\n' + mount
    )
    original_stat = Path.stat

    def mounted_stat(path, *args, **kwargs):
        st = original_stat(path, *args, **kwargs)
        if path == part:
            return os.stat_result((st.st_mode, st.st_ino, os.makedev(7, 2), *st[3:]))
        return st

    monkeypatch.setattr(Path, 'stat', mounted_stat)
    backing = image.stat()
    dev = f'{os.major(backing.st_dev)}:{os.minor(backing.st_dev)}'
    (tmp_path / 'loops').write_text(f'/dev/loop2 7:2 {dev} {backing.st_ino} 0 0 0\n')
    probe = tmp_path / 'losetup'
    probe.write_text('#!/bin/sh\ncat "$(dirname "$0")/loops"\n')
    probe.chmod(0o755)
    monkeypatch.setenv('PATH', f"{tmp_path}:{os.environ['PATH']}")
    return boot.main


@pytest.mark.parametrize('old,new', [
    ('part1', 'part1-ro'), ('loop2', 'loop3'), ('7:2', '7:9'), (' / ', ' /subdir '),
    ('rw,nosuid', 'ro,nosuid'), ('rw,uid', 'ro,uid'), ('rw,uid', 'rw,ro,uid'),
    ('exfat', 'ext4'), ('configfs', 'tmpfs'),
])
def test_boot_rejects_wrong_mount(tmp_path, camera, usb, old, new):
    info = tmp_path / 'proc/self/mountinfo'
    info.write_text(info.read_text().replace(old, new))
    assert camera() != 0
    assert usb.read_bytes() == b'original'


@pytest.mark.parametrize('fault', ['absent', 'bind', 'overmount', 'nested', 'hidden_gadget'])
def test_boot_requires_exclusive_mount(tmp_path, camera, usb, fault):
    info = tmp_path / 'proc/self/mountinfo'
    configfs, mount = info.read_text().splitlines(keepends=True)
    extra = mount.replace('7:2', '7:4')
    mounts = {
        'absent': '',
        'bind': mount + mount.replace('part1', 'alias'),
        'overmount': mount + extra,
        'nested': mount + extra.replace('part1', 'part1/TeslaCam'),
        'hidden_gadget': mount + extra.replace(str(tmp_path / 'part1'), '/sys/kernel/config/usb_gadget'),
    }
    info.write_text(configfs + mounts[fault])
    assert camera() != 0
    assert usb.read_bytes() == b'original'


@pytest.mark.parametrize('fault', [
    'other_image', 'second_loop', 'loop_ro', 'offset', 'limit', 'unreadable', 'malformed',
])
def test_boot_requires_one_matching_loop(tmp_path, camera, usb, fault):
    loops = tmp_path / 'loops'
    loop = loops.read_text()
    if fault == 'other_image':
        (tmp_path / 'cam.img').rename(tmp_path / 'old.img')
        (tmp_path / 'cam.img').touch()
    elif fault == 'second_loop':
        loops.write_text(loop + loop.replace('loop2 7:2', 'loop3 7:3'))
    elif fault in ('loop_ro', 'offset', 'limit'):
        fields = loop.split()
        fields[{'loop_ro': 6, 'offset': 4, 'limit': 5}[fault]] = '1'
        loops.write_text(' '.join(fields))
    elif fault == 'unreadable':
        loops.unlink()
    elif fault == 'malformed':
        loops.write_text(loop + 'incomplete\n')
    assert camera() != 0
    assert usb.read_bytes() == b'original'


@pytest.mark.parametrize('fault', ['export', 'legacy', 'unknown_usb', 'namespace', 'symlink'])
def test_boot_refuses_export_or_uncertain_environment(tmp_path, camera, usb, fault):
    part = tmp_path / 'part1'
    gadgets = tmp_path / 'sys/kernel/config/usb_gadget'
    if fault == 'export':
        lun = gadgets / 'teslausb/functions/mass_storage.usb0/lun.0'
        lun.mkdir(parents=True)
        (lun / 'file').write_text(str(tmp_path / 'cam.img'))
    elif fault == 'legacy':
        (tmp_path / 'sys/module/g_mass_storage').mkdir()
    elif fault == 'unknown_usb':
        gadgets.rmdir()
    elif fault == 'namespace':
        (tmp_path / 'proc/1/ns/mnt').unlink()
        (tmp_path / 'proc/1/ns/mnt').touch()
    elif fault == 'symlink':
        original = part.rename(tmp_path / 'original')
        part.symlink_to(original)
    assert camera() != 0
    assert usb.read_bytes() == b'original'


@pytest.mark.parametrize('change', ['remount', 'export', 'loop', 'config'])
def test_boot_rechecks_under_mode_lock(tmp_path, camera, usb, monkeypatch, change):
    import fcntl
    from helpers import camera_mount

    scan = CleanupService.calculate_cleanup_plan
    check = camera_mount._check_usb_idle
    locked = []

    def after_scan(*args, **kwargs):
        plan = scan(*args, **kwargs)
        assert plan['total_count'] == 1
        if change == 'remount':
            path = tmp_path / 'proc/self/mountinfo'
            path.write_text(path.read_text().replace('36 25', '42 25'))
        elif change == 'export':
            (tmp_path / 'sys/kernel/config/usb_gadget/teslausb').mkdir()
        elif change == 'loop':
            (tmp_path / 'loops').write_text('')
        elif change == 'config':
            path = tmp_path / 'config.yaml'
            path.write_text(path.read_text().replace('cam.img', 'alternate.img'))
            os.link(tmp_path / 'cam.img', tmp_path / 'alternate.img')
        return plan

    def check_lock():
        fd = os.open(tmp_path, os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked.append(False)
            except BlockingIOError:
                locked.append(True)
        finally:
            os.close(fd)
        check()

    monkeypatch.setattr(CleanupService, 'calculate_cleanup_plan', after_scan)
    monkeypatch.setattr(camera_mount, '_check_usb_idle', check_lock)
    assert camera() != 0
    assert usb.read_bytes() == b'original'
    if change == 'remount':
        assert locked == [False, True]


@pytest.mark.parametrize('filesystem', ['vfat', 'exfat'])
def test_boot_verified_camera_retry(tmp_path, camera, usb, filesystem):
    info = tmp_path / 'proc/self/mountinfo'
    info.write_text(info.read_text().replace('exfat', filesystem))
    gadget = tmp_path / 'sys/kernel/config/usb_gadget/teslausb'
    gadget.mkdir()
    assert camera() != 0
    assert usb.read_bytes() == b'original'
    gadget.rmdir()
    assert camera() == 0
    assert not usb.exists()
    assert camera() == 0


def presentation_gate(root):
    import subprocess

    result = subprocess.run(
        ['bash', '-ec', 'source scripts/config.sh; GADGET_DIR=$1; lock_usb_mode', 'gate', root],
        cwd=Path(config.__file__).parents[2], capture_output=True, text=True, timeout=10,
    )
    if result.returncode not in (0, 75):
        pytest.fail(result.stderr)
    return result.returncode


@pytest.mark.parametrize('operation', ['startup', 'legacy', 'save'])
def test_settings_leave_presentation_available(tmp_path, usb, monkeypatch, operation):
    from helpers import config_updater
    from services import cleanup_service

    gates = [presentation_gate(tmp_path)]
    if operation == 'save':
        monkeypatch.setattr(config_updater, 'CONFIG_YAML', tmp_path / 'config.yaml')

        def update(cfg):
            gates.append(presentation_gate(tmp_path))
            return {'example': True}

        config_updater.update_config_yaml(update)
        assert yaml.safe_load((tmp_path / 'config.yaml').read_text())['example']
    else:
        if operation == 'legacy':
            legacy(tmp_path)
        seed = cleanup_service._seed_default_retention_from_legacy_yaml

        def overlap(cfg):
            gates.append(presentation_gate(tmp_path))
            return seed(cfg)

        monkeypatch.setattr(cleanup_service, '_seed_default_retention_from_legacy_yaml', overlap)
        assert migrate(tmp_path)['migrated'] == (operation == 'legacy')
    gates.append(presentation_gate(tmp_path))
    assert gates == [0, 0, 0]


def test_automatic_cleanup_excludes_presentation_through_unlink(tmp_path, camera, usb, monkeypatch):
    unlink = os.remove
    gates = []

    def observe(path, *args, **kwargs):
        if Path(path) == usb:
            gates.append(presentation_gate(tmp_path))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, 'remove', observe)
    assert camera() == 0
    assert not usb.exists()
    assert gates == [75]
    assert presentation_gate(tmp_path) == 0


def test_busy_mode_defers_deletion_until_retry(tmp_path, camera, usb):
    import fcntl

    fd = os.open(tmp_path, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert camera() != 0
        assert usb.read_bytes() == b'original'
    finally:
        os.close(fd)
    assert camera() == 0
    assert not usb.exists()
