"""Dashboard administrator session endpoints."""

from ipaddress import ip_address

from flask import Blueprint, jsonify, request

from helpers import admin_gate as gate

admin_bp = Blueprint('admin', __name__, url_prefix='/admin')


@admin_bp.errorhandler(gate.Denied)
def denied(error):
    return error.response()


@admin_bp.after_request
def private(response):
    response.cache_control.no_store = True
    return response


@admin_bp.get('/status')
def status():
    gate.check_request(request)
    if request.scheme == 'https':
        transport = 'https'
    else:
        try:
            addr = ip_address(request.remote_addr)
            local = (getattr(addr, 'ipv4_mapped', None) or addr).is_loopback
        except ValueError:
            local = False
        transport = 'loopback' if local else 'plain_http'
    return jsonify(enrollment=gate.enrollment(), transport=transport)


@admin_bp.post('/unlock')
def unlock():
    token = gate.unlock(request)
    response = jsonify(unlocked=True)
    response.set_cookie(gate.COOKIE, token, httponly=True, secure=request.is_secure,
                        samesite='Strict', path='/')
    return response


@admin_bp.post('/lock')
def lock():
    try:
        gate.lock(request)
        response = jsonify(unlocked=False)
    except gate.Denied as error:
        if error.reason not in ('expired', 'unknown_session'):
            raise
        response = error.response()
    response.delete_cookie(gate.COOKIE, httponly=True, secure=request.is_secure,
                           samesite='Strict', path='/')
    return response
