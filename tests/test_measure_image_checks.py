import json
import subprocess

import pytest

from scripts import measure_image_checks as measure


def test_measurement_grid_and_first_crossing(tmp_path):
    work = tmp_path / 'unused'
    args = measure.parse_args(['--work', str(work), '--fs', 'vfat', 'exfat',
                               '--size-gib', '4', '256', '--files', '1000', '8000',
                               '--fill', '50', '90'])
    assert args.work == work and not work.exists()
    assert args.fs == ['vfat', 'exfat'] and args.size_gib == [4, 256]
    assert args.files == [1000, 8000] and args.fill == [50, 90]
    rows = [{'seconds': value, 'outcome': 'clean'} for value in (1.75, 1.76, 2.1)]
    assert measure.first_crossing(rows, 0.25) == rows[1]
    assert measure.first_crossing(rows[:2], 0.1) is None


def test_failed_and_timed_out_samples_cross_per_filesystem_and_sweep_continues(
        tmp_path, monkeypatch, capsys):
    args = measure.parse_args(['--work', str(tmp_path), '--size-gib', '4', '--files', '1'])
    image = tmp_path / 'synthetic.img'
    monkeypatch.setattr(measure, 'prepare', lambda path, *_: path.touch(exist_ok=False))
    samples = iter([RuntimeError('child exited'), 'clean', 'dirty',
                    subprocess.TimeoutExpired('checker', 300)])

    def sample(path):
        assert path.exists()
        result = next(samples)
        if isinstance(result, Exception):
            raise result
        return dict(seconds=0.1, outcome=result)

    monkeypatch.setattr(measure, 'measure', sample)
    measure.run_grid(args, image, tmp_path, 0.25)
    *rows, summary = map(json.loads, capsys.readouterr().out.splitlines())
    assert [r['outcome'] for r in rows] == ['failed', 'clean', 'dirty', 'timeout']
    assert summary['first_crossing'] == {'vfat': rows[0], 'exfat': rows[3]}
    assert measure.first_crossing([dict(seconds=0.1, outcome='errors')], 0.25) is None
    assert not image.exists()


def test_partial_image_removed_when_preparation_fails(tmp_path, monkeypatch):
    args = measure.parse_args(['--work', str(tmp_path)])
    image = tmp_path / 'synthetic.img'

    def fail(path, *_):
        path.touch()
        raise OSError('no space')

    monkeypatch.setattr(measure, 'prepare', fail)
    with pytest.raises(OSError, match='no space'):
        measure.run_grid(args, image, tmp_path, 0.25)
    assert not image.exists()
