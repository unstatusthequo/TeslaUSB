"""Local operator access to incident requests, without vault administration."""

import re
import secrets
import sqlite3

from flask import Blueprint, abort, jsonify, make_response, render_template, request

from services import incident_window

incident_bp = Blueprint('incident', __name__)


@incident_bp.before_request
def local_only():
    if (request.remote_addr not in ('127.0.0.1', '::1')
            or not re.fullmatch(r'(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?', request.host)
            or request.headers.get('Origin', request.host_url[:-1]) != request.host_url[:-1]):
        abort(403)


@incident_bp.after_request
def private(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@incident_bp.get('/incident')
def action():
    nonce = secrets.token_hex(16)
    page = make_response(render_template('incident.html', nonce=nonce))
    page.headers['Content-Security-Policy'] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
    return page


@incident_bp.route('/api/incident', methods=['GET', 'POST'])
def incident():
    try:
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer ') or not incident_window.authorized(auth[7:]):
            return jsonify(error='Enter a valid incident token.'), 401
        if request.method == 'POST':
            return jsonify(incident_window.preserve()), 202
        if 'id' in request.args:
            key = request.args.get('id', type=int)
            if key is None or not 0 < key < 2**63:
                return jsonify(error='Invalid request ID.'), 400
            return jsonify(incident_window.lookup(key))
        return jsonify(incident_window.latest())
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return jsonify(error='Request unavailable. Check the incident settings and free space.'), 503
