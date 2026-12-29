def test_measurement_grid_and_first_crossing(tmp_path):
    from scripts import measure_image_checks as measure

    work = tmp_path / 'unused'
    args = measure.parse_args(['--work', str(work), '--fs', 'vfat', 'exfat',
                               '--size-gib', '4', '256', '--files', '1000', '8000',
                               '--fill', '50', '90'])
    assert args.work == work and not work.exists()
    assert args.fs == ['vfat', 'exfat'] and args.size_gib == [4, 256]
    assert args.files == [1000, 8000] and args.fill == [50, 90]
    rows = [{'seconds': value} for value in (1.75, 1.76, 2.1)]
    assert measure.first_crossing(rows, 0.25) == rows[1]
    assert measure.first_crossing(rows[:2], 0.1) is None
