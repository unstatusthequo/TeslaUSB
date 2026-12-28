"""Owner CLI for the local incident vault."""

import argparse
from contextlib import redirect_stdout
import json
import sqlite3
import sys

with redirect_stdout(sys.stderr):
    import verify_incident
    from services import incident_export, incident_setup
    from services import incident_vault as vault
    from services import incident_window as window


def setup():
    checks = incident_setup.readiness()
    for item in checks:
        state = 'ready' if item['ready'] else 'not ready'
        print(f"{item['name']} [{state}] {item['detail']} {item['action']}".rstrip())
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return int(any(not item['ready'] for item in checks))

    def confirm(question):
        try:
            return input(question + ' Type yes to continue: ').strip().lower() == 'yes'
        except EOFError:
            return False

    by_name = {item['name']: item for item in checks}
    key = by_name['signing_key']
    token = by_name['web_token']
    space_ready = by_name['space']['ready']
    public = None
    if key['ready']:
        public = vault.public_key()
    elif (space_ready and key['detail'] == incident_setup.MISSING
          and confirm('Initialize the signing key once (init-key)?')):
        try:
            public = vault.init_key()
        except FileExistsError:
            public = vault.public_key()
            print('Kept the existing signing key.')
    if public:
        print('Save this public key in a trusted file off the Pi. Show it again with public-key.')
        print(public['public_key'])
    existing = 'Use your saved token. Running web-token invalidates the previous token.'
    if token['ready']:
        print(existing)
    elif (space_ready and public and token['detail'] == incident_setup.MISSING
          and confirm('Create and show a new token on this private console?')):
        try:
            value = window.web_token(replace=False)['token']
        except sqlite3.IntegrityError:
            print(existing)
        else:
            print('Save this token privately. It is shown only once.')
            print(value)

    print('While parked, open http://127.0.0.1/incident on the Pi. From another computer run')
    print('ssh -N -L 8080:127.0.0.1:80 pi@teslausb.local (adjust account, host and web port)')
    print('and open http://127.0.0.1:8080/incident. Enter the token only in the page and select Unlock.')
    print('Keep it out of URLs, logs and browser storage. If disconnected, reload and unlock to check latest.')
    remaining = [item for item in incident_setup.readiness() if not item['ready']]
    print('Setup incomplete. Resolve the checks and rerun setup.' if remaining else 'Setup ready.')
    for item in remaining:
        print(f"{item['name']} [not ready] {item['action']}")
    print('Setup does not protect a copy. Wait for the request to complete and verify each vault ID')
    print('with sudo python3 scripts/web/incident.py status <id> before relying on a protected copy.')
    return int(bool(remaining))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('setup', help='check and configure incident protection while parked')
    commands.add_parser('preserve', help='request the configured incident window now')
    commands.add_parser('request', help='look up an incident request').add_argument('id', type=int)
    commands.add_parser('latest', help='show the latest preservation request')
    commands.add_parser('web-token', help='enable local incident access and replace any previous token')
    commands.add_parser('init-key', help='create a new incident key without replacing an existing key')
    commands.add_parser('public-key', help='display the incident signing public key')
    verify = commands.add_parser('verify', help='check local evidence against an external checkpoint')
    verify.add_argument('id')
    verify.add_argument('--public-key', required=True)
    verify.add_argument('--head', required=True)
    export = commands.add_parser('export', allow_abbrev=False, help='package protected videos',
                                 description=verify_incident.WARNING)
    export.add_argument('id')
    export.add_argument('--public-key', required=True)
    export.add_argument('--head', required=True)
    for group, fields in incident_export.FIELDS.items():
        help_text = 'include event fields ' + ', '.join(fields)
        if group in incident_export.SAMPLES:
            help_text += ' and the first video sample of ' + ', '.join(incident_export.SAMPLES[group])
        export.add_argument('--' + group, action='store_true', help=help_text)
    commands.add_parser('list', help='show space and recorded incident IDs')
    commands.add_parser('plan', help='preview exact files and space').add_argument('paths', nargs='+')
    lock = commands.add_parser('lock', help='copy the previewed selection')
    lock.add_argument('id')
    lock.add_argument('paths', nargs='+')
    commands.add_parser('status', help='rehash protected copies').add_argument('id')
    commands.add_parser('resume', help='retry missing originals').add_argument('id')
    release = commands.add_parser('release', help='permanently remove only the listed vault copies')
    release.add_argument('id')
    release.add_argument('--confirm', required=True, metavar='REPEAT_ID')
    args = parser.parse_args(argv)
    try:
        if args.command == 'setup':
            return setup()
        if args.command == 'preserve':
            report = window.preserve()
        elif args.command == 'request':
            report = window.lookup(args.id)
        elif args.command == 'latest':
            report = window.latest()
        elif args.command == 'web-token':
            report = window.web_token()
        elif args.command == 'init-key':
            report = vault.init_key()
        elif args.command == 'public-key':
            report = vault.public_key()
        elif args.command == 'verify':
            report = vault.verify(args.id, args.public_key, args.head)
        elif args.command == 'export':
            print(verify_incident.WARNING, file=sys.stderr)
            groups = [group for group in incident_export.FIELDS if getattr(args, group)]
            report = incident_export.export(args.id, args.public_key, args.head, groups)
        elif args.command == 'plan':
            report = vault.plan(args.paths)
        elif args.command == 'lock':
            report = vault.lock(args.id, args.paths)
        elif args.command == 'list':
            report = vault.inventory()
        elif args.command == 'release':
            report = vault.release(args.id, confirm=args.confirm)
        elif args.command == 'resume':
            report = vault.resume(args.id)
        else:
            report = vault.status(args.id)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        print(f'Vault operation stopped: {error}', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    if args.command in ('lock', 'resume', 'release'):
        expected = 'released' if args.command == 'release' else 'protected'
        return 0 if report['state'] == expected else 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
