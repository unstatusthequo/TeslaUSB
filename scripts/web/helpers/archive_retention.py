"""Resolve the archive age limit from one live or cached settings snapshot."""


def default_days(*periods):
    for value in periods:
        try:
            days = int(value)
        except (ValueError, TypeError, OverflowError):
            continue
        if days > 0:
            return days
    return 30


def override_days(policies, default):
    """None inherits the default. Zero suspends age pruning until the row is corrected."""
    row = policies.get('ArchivedClips') if isinstance(policies, dict) else None
    if not isinstance(row, dict):
        return None
    enabled = row.get('enabled')
    if isinstance(enabled, str):
        enabled = enabled.strip().lower()
        if enabled in ('false', '0', 'no', 'off', ''):
            return None
        if enabled not in ('true', '1', 'yes', 'on', 'checked'):
            return 0
    elif not enabled:
        return None

    days = row.get('retention_days')
    if days is None:
        return None
    if isinstance(days, str):
        digits = days.strip()
        if not digits.isdecimal() or len(digits) > 10:
            return 0
        days = int(digits)
    elif isinstance(days, float) and days.is_integer():
        days = int(days)
    if type(days) is not int or not 1 <= days <= 3650:
        return 0

    # A legacy truthy switch may protect clips for longer, never delete them sooner.
    return days if enabled is True else max(days, default)


def live_default(cfg):
    cleanup = cfg.get('cleanup') if isinstance(cfg.get('cleanup'), dict) else {}
    cloud = cfg.get('cloud_archive') if isinstance(cfg.get('cloud_archive'), dict) else {}
    archive = cfg.get('archive') if isinstance(cfg.get('archive'), dict) else {}
    return default_days(cleanup.get('default_retention_days'), cloud.get('archived_clips_retention_days'),
                        archive.get('retention_days'))
