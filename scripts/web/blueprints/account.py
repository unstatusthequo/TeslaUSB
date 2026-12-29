"""Administrator-only Raspberry Pi OS login settings."""

from dataclasses import asdict

from flask import Blueprint, jsonify, request

import config
from helpers.admin_gate import admin_json
from services import os_account

account_bp = Blueprint('account', __name__, url_prefix='/admin/account')


@account_bp.get('')
@admin_json()
def account():
    try:
        return jsonify(asdict(os_account.account_view()))
    except os_account.AccountError as error:
        return jsonify(message=str(error)), 409


def _rename_refused():
    return jsonify(message=(
        f'TeslaUSB was installed for {config.TARGET_USER}. Renaming changes its home folder, '
        'Samba user, sudo rules and service group. Reinstall under the new user, '
        'see docs/operator/SSH_ACCOUNT.md.'
    )), 409


@account_bp.post('/rename')
@admin_json()
def rename():
    return _rename_refused()


@account_bp.post('/password')
@admin_json(step_up_field='passphrase')
def password():
    body = request.get_json()
    if body.keys() - {'new', 'confirm', 'passphrase'}:
        return _rename_refused()
    try:
        os_account.change_password(body.get('new'), body.get('confirm'))
    except os_account.InvalidPassword as error:
        return jsonify(message=str(error)), 400
    except os_account.AccountError as error:
        return jsonify(message=str(error)), 409
    return jsonify(message='Raspberry Pi OS password changed.')
