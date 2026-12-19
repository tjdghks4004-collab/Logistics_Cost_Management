import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('activation', Path(__file__).with_name('activate-hub-sso.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
PROJECT = Path(__file__).resolve().parent.parent


class SwitchTest(unittest.TestCase):
    def exercise(self, failure=False):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp)
            root, stage, systemd = (parent/name for name in ('app', 'stage', 'systemd'))
            for folder in (root/'data', stage/'base', stage/'incoming', stage/'app', systemd): folder.mkdir(parents=True)
            originals = {}
            for name in m.FILES:
                base = subprocess.check_output(['git', 'show', '7726290889123f0e2a5b8ce28f18a9a61fffb205:'+name], cwd=PROJECT)
                # Simulate a deployment-only customization, untouched by SSO.
                originals[name] = b'// preserved business customization\n' + base
                (root/name).write_bytes(originals[name])
                (stage/'base'/name).write_bytes(base)
                shutil.copy2(PROJECT/name, stage/'incoming'/name)
                merged = subprocess.check_output(['git', 'merge-file', '-p', str(root/name), str(stage/'base'/name), str(stage/'incoming'/name)])
                (stage/'app'/name).write_bytes(merged)
            database = root/'data/logistics.sqlite'
            with sqlite3.connect(database) as db:
                db.executescript("CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT,role TEXT,active INTEGER); INSERT INTO users VALUES(1,'owner','admin',1); CREATE TABLE sessions(user_id INTEGER); INSERT INTO sessions VALUES(1); CREATE TABLE audit(at TEXT,actor TEXT,action TEXT,details TEXT); CREATE TABLE workspace(document TEXT); INSERT INTO workspace VALUES('business-data'); CREATE TABLE drafts(user_id INTEGER,document TEXT); INSERT INTO drafts VALUES(1,'private-draft');")
            env = parent/'hub.env';env.write_text('HUB_ORIGIN=https://hub.example\nHUB_CLIENT_SECRET='+'a'*64+'\n');env.chmod(0o600)
            args = SimpleNamespace(expected_host='test-host', root=root, stage=stage, env_file=env, origin='https://logistics.example', unit='scm-logistics.service', local_username='owner', hub_user_id='11111111-1111-1111-1111-111111111111')
            calls=[]
            def run(command):
                if command[:2] == ['systemctl','show']: return str(root)
                if command[0] == 'systemctl': calls.append(command)
                else:
                    command = list(command)
                    if command[0] == '/usr/bin/node': command[0] = shutil.which('node')
                    subprocess.run(command, check=True, capture_output=True)
                return ''
            def verify(origin):
                self.assertEqual((systemd/(args.unit+'.d')/'90-hub-sso.conf').read_text(), '[Service]\nEnvironmentFile='+str(env)+'\n')
                if failure: raise RuntimeError('simulated HTTPS failure')
            with patch.object(m, 'SYSTEMD_ROOT', systemd), patch.object(m.socket, 'gethostname', return_value='test-host'), patch.object(m.os, 'geteuid', return_value=0), patch.object(m, 'run', side_effect=run), patch.object(m, 'config', return_value=('https://hub.example','a'*64)), patch.object(m, 'validate_key'), patch.object(m, 'verify_service', side_effect=verify), patch.object(m.time, 'sleep'):
                if failure:
                    with self.assertRaisesRegex(RuntimeError, 'simulated'): m.activate(args)
                    for name in m.FILES: self.assertEqual((root/name).read_bytes(), originals[name])
                    self.assertFalse((systemd/(args.unit+'.d')/'90-hub-sso.conf').exists())
                else:
                    m.activate(args)
                    for name in m.FILES:
                        self.assertTrue((root/name).read_bytes().startswith(b'// preserved business customization'))
                        self.assertEqual((root/name).read_bytes(), (stage/'app'/name).read_bytes())
                with sqlite3.connect(database) as db:
                    self.assertEqual(db.execute('SELECT * FROM workspace').fetchall(), [('business-data',)])
                    self.assertEqual(db.execute('SELECT * FROM drafts').fetchall(), [(1,'private-draft')])
                    self.assertEqual(db.execute('SELECT * FROM hub_accounts').fetchall(), [(args.hub_user_id,1)])
                self.assertEqual(calls[-1], ['systemctl','start',args.unit])

    def test_success_preserves_business_customizations_and_data(self): self.exercise()
    def test_failure_restores_code_and_config_without_replacing_database(self): self.exercise(True)

    def test_wrong_client_secret_rejected_before_switch(self):
        with patch.object(m, 'request', return_value=(401,{},b'')):
            with self.assertRaisesRegex(RuntimeError,'not stopped'): m.validate_key('https://hub.example','bad')
        with patch.object(m, 'request', return_value=(403,{},json.dumps({'error':'업무 접근 권한이 없거나 로그인이 만료되었습니다.'}).encode())):
            m.validate_key('https://hub.example','valid')

    def test_http_checks_preserve_redirects_and_header_casing(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                mapping = {'/api/status': (200, None, b'{"sso":true}'), '/api/state': (401, None, b'{}'), '/login.html': (302, '/auth/hub', b''), '/auth/hub': (302, 'https://hub.example/sso/authorize?module=logistics&state=abc', b'')}
                status, location, body = mapping[self.path]
                self.send_response(status)
                if location: self.send_header('location', location)
                self.end_headers(); self.wfile.write(body)
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length',0)))
                self.send_response(403); self.end_headers()
        server = ThreadingHTTPServer(('127.0.0.1',0), Handler)
        thread = threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try: m.verify_service('http://127.0.0.1:'+str(server.server_port))
        finally: server.shutdown(); server.server_close(); thread.join()

    def test_environment_file_with_actual_systemd_parser(self):
        if not shutil.which('systemd-analyze'):
            self.skipTest('systemd-analyze unavailable')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'probe.service'
            common = '[Unit]\nDescription=Parser regression\nDefaultDependencies=no\n[Service]\nExecStart=/bin/true\n'
            env = {**os.environ, 'XDG_RUNTIME_DIR': directory}
            command = ['systemd-analyze','--user','verify','--generators=no','--man=no',str(path)]
            path.write_text(common+'EnvironmentFile="/etc/example/hub.env"\n')
            broken = subprocess.run(command, capture_output=True, text=True, env=env)
            self.assertIn('path is not absolute', broken.stderr)
            path.write_text(common+m.environment_dropin(Path('/etc/example/hub.env')).replace('[Service]\n',''))
            fixed = subprocess.run(command, capture_output=True, text=True, env=env)
            self.assertEqual(fixed.returncode,0,fixed.stderr)
            self.assertNotIn('EnvironmentFile=',fixed.stderr)
        for invalid in (Path('relative.env'), Path('/etc/space name.env'), Path('/etc/%x.env')):
            with self.assertRaises(RuntimeError): m.environment_dropin(invalid)

    def test_conflicting_identity_rolls_back_mapping(self):
        with tempfile.TemporaryDirectory() as temp:
            database=Path(temp)/'db.sqlite'
            with sqlite3.connect(database) as db:
                db.executescript("CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT,role TEXT,active INTEGER); INSERT INTO users VALUES(1,'owner','admin',1); CREATE TABLE hub_accounts(hub_id TEXT PRIMARY KEY,user_id INTEGER UNIQUE); INSERT INTO hub_accounts VALUES('someone-else',1);")
            with self.assertRaisesRegex(RuntimeError,'conflicts'): m.link(database,'owner','new-id')
            with sqlite3.connect(database) as db: self.assertEqual(db.execute('SELECT * FROM hub_accounts').fetchall(), [('someone-else',1)])


if __name__ == '__main__': unittest.main()
