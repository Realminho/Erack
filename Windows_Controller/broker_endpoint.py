"""Resolve the exact Controller endpoint and decide whether local startup is safe."""
import ipaddress
import socket


def connect_endpoint(host, port):
    host = str(host).strip()
    # A wildcard is a listener address, not a connect destination.
    return ('127.0.0.1' if host == '0.0.0.0' else host, int(port))


def local_address(host):
    """Binding port zero checks all locally assigned IPv4 NICs, without sending packets."""
    if host.lower() == 'localhost':
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.version != 4:
            return ip.is_loopback
        if ip.is_loopback or ip.is_unspecified:
            return True
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((str(ip), 0))
        return True
    except (OSError, ValueError):
        return False


def prepare_endpoint(host, port, mode, diagnose, ensure, is_local=local_address):
    """Existing MQTT first; only launch locally for an assigned local address."""
    target, port = connect_endpoint(host, port)
    report = diagnose(target, port, timeout=3.0)
    local = is_local(host)
    if report.get('mqtt'):
        return True, 'LOCAL' if local else 'EXTERNAL', 'Existing MQTT accepted at %s:%s' % (target, port), report
    if not local:
        return True, 'EXTERNAL', 'Not a local IP; no Mosquitto startup. Connecting directly to %s:%s' % (target, port), report
    if report.get('tcp'):
        return False, 'LOCAL', 'TCP open but MQTT rejected/failed. Check listener/authentication; no second broker started.', report
    ok, detail = ensure(host, port, auto_install=True, validate_via_windows=True, listen_all=mode)
    if not ok:
        return False, 'LOCAL', detail, report
    report = diagnose(target, port, timeout=3.0)
    return bool(report.get('mqtt')), 'LOCAL', detail, report
