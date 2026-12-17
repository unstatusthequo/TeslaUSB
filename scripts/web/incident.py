"""Owner CLI for the local incident vault."""

import argparse
from contextlib import redirect_stdout
import json
import sys

with redirect_stdout(sys.stderr):
    from services import incident_vault as vault


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('init-key', help='create a new incident key without replacing an existing key')
    commands.add_parser('public-key', help='display the incident signing public key')
    verify = commands.add_parser('verify', help='check local evidence against an external checkpoint')
    verify.add_argument('id')
    verify.add_argument('--public-key', required=True)
    verify.add_argument('--head', required=True)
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
        if args.command == 'init-key':
            report = vault.init_key()
        elif args.command == 'public-key':
            report = vault.public_key()
        elif args.command == 'verify':
            report = vault.verify(args.id, args.public_key, args.head)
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
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'Vault operation stopped: {error}', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    if args.command in ('lock', 'resume', 'release'):
        expected = 'released' if args.command == 'release' else 'protected'
        return 0 if report['state'] == expected else 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
