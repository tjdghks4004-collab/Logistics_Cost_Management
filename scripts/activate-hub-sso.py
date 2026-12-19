"""Switch an existing systemd logistics installation to its staged HUB adapter."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

SYSTEMD_ROOT = Path('/etc/systemd/system')
FILES = ('server.mjs', 'api-client.mjs', 'app.mjs')
HASHES = ('608b73c843ec3dedf28cb3b14855fef1919e8cf7d9d040258bd7a583af905f85',
          'c6c5439551aada2fed4b213f6ac63bbb74cd28e6f1d6cc5d5f926bfee90c9b00',
          '2da24178060404fb16dc96f4ebd23ff31d0b2a4fc9ff35c9e5854349a5378595')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args): return None


def request(url, data=None, headers=None):
    opener = build_opener(NoRedirect())
    req = Request(url, data=json.dumps(data).encode() if data is not None else None,
                  headers={'Content-Type': 'application/json', **(headers or {})})
    try:
        response = opener.open(req, timeout=10)
    except HTTPError as error:
        response = error
    with response:
        return response.status, {key.lower(): value for key, value in response.headers.items()}, response.read()


def run(command):
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError('Command failed: ' + ' '.join(command[:2]))
    return result.stdout


def config(path):
    if path.stat().st_mode & 0o077 or path.stat().st_uid != 0:
        raise RuntimeError('HUB environment file must be root-owned and private')
    values = dict(line.split('=', 1) for line in path.read_text().splitlines() if line)
    origin, secret = values.get('HUB_ORIGIN', ''), values.get('HUB_CLIENT_SECRET', '')
    parsed = urlsplit(origin)
    if parsed.scheme != 'https' or parsed.netloc != parsed.hostname or parsed.path or parsed.query or parsed.fragment:
        raise RuntimeError('Invalid HUB HTTPS origin')
    if not re.fullmatch('[a-f0-9]{64}', secret): raise RuntimeError('Invalid client key')
    return origin, secret


def validate_key(origin, secret):
    # A nonexistent token reaches token validation only after client authentication.
    status, _, body = request(origin + '/api/sso/introspect',
                           {'module': 'logistics', 'token': 'staging-probe-nonexistent'},
                           {'Authorization': 'Bearer ' + secret})
    try:
        accepted = status == 403 and json.loads(body).get('error') == '업무 접근 권한이 없거나 로그인이 만료되었습니다.'
    except (ValueError, AttributeError):
        accepted = False
    if not accepted:
        raise RuntimeError('HUB client authentication failed; service was not stopped')


def verify_service(origin):
    status, _, body = request(origin + '/api/status')
    if status != 200 or json.loads(body).get('sso') is not True:
        raise RuntimeError('SSO status check failed')
    if request(origin + '/api/state')[0] != 401:
        raise RuntimeError('Unauthenticated business API must be denied')
    if request(origin + '/api/login', {})[0] != 403:
        raise RuntimeError('Local login must be disabled')
    status, headers, _ = request(origin + '/login.html')
    if status != 302 or headers.get('location') != '/auth/hub':
        raise RuntimeError('Login redirect check failed')
    status, headers, _ = request(origin + '/auth/hub')
    location = urlsplit(headers.get('location', ''))
    if status != 302 or location.path != '/sso/authorize' or 'module=logistics' not in location.query:
        raise RuntimeError('HUB authorization redirect check failed')


def install(source, target):
    metadata = target.stat()
    temporary = target.with_name(target.name + '.hub-sso-new')
    shutil.copyfile(source, temporary)
    os.chmod(temporary, metadata.st_mode & 0o777)
    os.chown(temporary, metadata.st_uid, metadata.st_gid)
    os.replace(temporary, target)


def link(database, username, hub_id):
    with sqlite3.connect(database, timeout=15) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        user = db.execute('SELECT id,role,active FROM users WHERE username=?', (username,)).fetchone()
        if not user or user[1:] != ('admin', 1): raise RuntimeError('Selected local administrator changed')
        db.execute('CREATE TABLE IF NOT EXISTS hub_accounts(hub_id TEXT PRIMARY KEY,user_id INTEGER UNIQUE NOT NULL REFERENCES users(id))')
        rows = db.execute('SELECT hub_id,user_id FROM hub_accounts WHERE hub_id=? OR user_id=?', (hub_id, user[0])).fetchall()
        if rows and rows != [(hub_id, user[0])]: raise RuntimeError('Existing identity mapping conflicts')
        if not rows:
            db.execute('INSERT INTO hub_accounts VALUES(?,?)', (hub_id, user[0]))
            db.execute('DELETE FROM sessions WHERE user_id=?', (user[0],))
            db.execute('INSERT INTO audit(at,actor,action,details) VALUES(?,?,?,?)',
                       (time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'host-admin', 'hub-account-linked',
                        json.dumps({'hubId': hub_id, 'userId': user[0], 'username': username})))


def environment_dropin(path):
    value = str(path)
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+', value):
        raise RuntimeError('Environment file requires a simple absolute path')
    # systemd parses this directive as a path, not a shell-quoted argument.
    return '[Service]\nEnvironmentFile=' + value + '\n'


def activate(args):
    if os.geteuid() != 0 or socket.gethostname() != args.expected_host:
        raise RuntimeError('Run as root on the expected logistics host')
    root, stage = args.root.resolve(), args.stage.resolve()
    database = root / 'data/logistics.sqlite'
    if not database.is_file(): raise RuntimeError('Existing logistics database not found')
    if not re.fullmatch('[a-f0-9-]{36}', args.hub_user_id): raise RuntimeError('Invalid HUB user UUID')
    for value in (args.origin,):
        parsed = urlsplit(value)
        if parsed.scheme != 'https' or parsed.netloc != parsed.hostname or parsed.path or parsed.query or parsed.fragment:
            raise RuntimeError('An exact public HTTPS origin is required')
    unit = args.unit
    if not re.fullmatch(r'[a-zA-Z0-9_.@-]+\.service', unit): raise RuntimeError('Invalid systemd unit')
    if run(['systemctl', 'show', unit, '-p', 'WorkingDirectory', '--value']).strip() != str(root):
        raise RuntimeError('Unexpected service working directory')
    dropin = SYSTEMD_ROOT / (unit + '.d') / '90-hub-sso.conf'
    if dropin.exists(): raise RuntimeError('SSO drop-in already exists; refusing a second activation')
    for name, expected in zip(FILES, HASHES):
        if hashlib.sha256((stage / 'incoming' / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError('Staged adapter hash mismatch')
        result = subprocess.run(['git', 'merge-file', '-p', str(root/name), str(stage/'base'/name), str(stage/'incoming'/name)], capture_output=True)
        if result.returncode or result.stdout != (stage/'app'/name).read_bytes():
            raise RuntimeError('Current source differs from the verified merge; restage before switching')
        run(['/usr/bin/node', '--check', str(stage/'app'/name)])
    dropin_content = environment_dropin(args.env_file)
    hub_origin, secret = config(args.env_file)
    validate_key(hub_origin, secret)
    recovery = Path(tempfile.mkdtemp(prefix='logistics-sso-switch-', dir=root.parent))
    os.chmod(recovery, 0o700)
    for name in FILES: shutil.copy2(root/name, recovery/name)
    unit_path = SYSTEMD_ROOT / unit
    if unit_path.is_file(): shutil.copy2(unit_path, recovery/unit)
    shutil.copy2(__file__, recovery/'activate-hub-sso.py')
    state = {'root': str(root), 'unit': unit, 'dropin': str(dropin), 'completed': False}
    (recovery/'state.json').write_text(json.dumps(state))
    changed = False
    try:
        changed = True
        run(['systemctl', 'stop', unit])
        with sqlite3.connect(database.resolve().as_uri()+'?mode=ro', uri=True) as original:
            with sqlite3.connect(recovery/'logistics.sqlite') as snapshot:
                original.backup(snapshot)
                if snapshot.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Fresh database backup failed validation')
        link(database, args.local_username, args.hub_user_id)
        for name in FILES: install(stage/'app'/name, root/name)
        dropin.parent.mkdir(mode=0o755, exist_ok=True)
        dropin.write_text(dropin_content)
        dropin.chmod(0o644)
        run(['systemctl', 'daemon-reload'])
        run(['systemctl', 'start', unit])
        for attempt in range(20):
            try:
                verify_service(args.origin)
                break
            except Exception:
                if attempt == 19: raise
                time.sleep(0.5)
        state['completed'] = True
        (recovery/'state.json').write_text(json.dumps(state))
    except BaseException:
        if changed:
            rollback(recovery)
        raise
    print('PASS: HTTPS SSO configuration, local login/API denial, HUB redirect, explicit administrator mapping')
    print('LOGISTICS SSO ACTIVE:', args.origin)
    print('RECOVERY:', recovery)
    print('Next: sign in to the HUB and open logistics to verify the personal login.')


def rollback(recovery):
    state = json.loads((recovery/'state.json').read_text())
    root, unit = Path(state['root']), state['unit']
    run(['systemctl', 'stop', unit])
    for name in FILES: install(recovery/name, root/name)
    Path(state['dropin']).unlink(missing_ok=True)
    run(['systemctl', 'daemon-reload'])
    run(['systemctl', 'start', unit])
    print('ROLLBACK COMPLETE: previous code/config restored; business database was not replaced.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--stage', type=Path)
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--origin')
    parser.add_argument('--expected-host', required=True)
    parser.add_argument('--local-username')
    parser.add_argument('--hub-user-id')
    parser.add_argument('--unit', default='scm-logistics.service')
    parser.add_argument('--rollback', type=Path)
    args = parser.parse_args()
    def interrupted(*unused): raise InterruptedError('SSO activation interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    if args.rollback:
        if os.geteuid() != 0 or socket.gethostname() != args.expected_host:
            raise RuntimeError('Wrong host or missing root permissions')
        rollback(args.rollback.resolve())
    else:
        if not all((args.root, args.stage, args.env_file, args.origin, args.local_username, args.hub_user_id)):
            parser.error('All activation parameters are required')
        activate(args)


if __name__ == '__main__': main()
