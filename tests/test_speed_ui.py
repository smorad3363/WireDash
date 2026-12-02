import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import unittest
from flask import Flask
from types import SimpleNamespace
from modules.PeerSpeedUI import make_blueprint

class Auth(unittest.TestCase):
    def setUp(self):
        self.app=Flask('test');self.app.secret_key='test-only'
        self.cfg=SimpleNamespace(GetConfig=lambda *_:(True,True))
        self.app.register_blueprint(make_blueprint({},self.cfg))
        self.client=self.app.test_client()
    def login(self):
        self.client.set_cookie('authToken','test-admin')
        with self.client.session_transaction() as s:
            s.update(role='admin',username='test-admin',speed_csrf='token',speed_password_login=True)
    def test_api_derived_session_denied(self):
        self.login()
        with self.client.session_transaction() as s:s['speed_password_login']=False
        self.assertEqual(self.client.get('/api/ui/speed/settings').status_code,403)
    def test_upstream_success_without_password_cannot_grant_private_capability(self):
        from flask import jsonify
        self.app.add_url_rule('/api/authenticate','stub_login',lambda:jsonify(status=True),methods=['POST'])
        self.login()
        self.client.post('/api/authenticate',json={})
        self.assertEqual(self.client.get('/api/ui/speed/settings').status_code,403)
    def test_public_denied(self):
        self.assertEqual(self.client.get('/api/ui/speed/settings').status_code,403)
    def test_api_key_denied_even_with_session(self):
        self.login()
        self.assertEqual(self.client.get('/api/ui/speed/settings',headers={'wg-dashboard-apikey':'x'}).status_code,403)
    def test_auth_disabled_denied(self):
        self.login();self.cfg.GetConfig=lambda *_:(True,False)
        self.assertEqual(self.client.get('/api/ui/speed/settings').status_code,403)
    def test_client_role_denied(self):
        self.login()
        with self.client.session_transaction() as s:s['role']='client'
        self.assertEqual(self.client.get('/api/ui/speed/settings').status_code,403)
    def test_csrf_and_origin_required(self):
        self.login()
        for headers in ({},{'X-Speed-CSRF':'token'},{'X-Speed-CSRF':'token','Origin':'https://evil.invalid'}):
            self.assertEqual(self.client.post('/api/ui/speed/settings',json={},headers=headers).status_code,403)
    def test_valid_admin_reaches_handler(self):
        self.login()
        self.assertEqual(self.client.post('/api/ui/speed/settings',json={},headers={
            'X-Speed-CSRF':'token','Origin':'http://localhost'}).status_code,409)

    def test_sharing_requires_admin_session_and_same_origin_for_writes(self):
        from tempfile import TemporaryDirectory
        from modules.PeerSharing import PeerSharing
        from modules.PeerSharingPolicy import DEFAULT_POLICY

        with TemporaryDirectory() as folder:
            path = '/api/ui/speed/sharing'
            self.cfg.SharingGuard = PeerSharing(Path(folder) / 'sharing.db')
            self.assertEqual(self.client.get(path).status_code, 403)
            self.login()
            self.assertEqual(self.client.get(path, headers={'wg-dashboard-apikey': 'x'}).status_code, 403)
            self.assertEqual(self.client.get(path).get_json()['data']['policy']['mode'], 'off')
            payload = {'revision': 0, 'policy': {**DEFAULT_POLICY, 'mode': 'observe'}}
            self.assertEqual(self.client.post(path, json=payload).status_code, 403)
            headers = {'X-Speed-CSRF': 'token', 'Origin': 'http://localhost'}
            self.assertEqual(self.client.post(path, json=payload, headers=headers).status_code, 200)
            self.assertEqual(self.client.post(path, json=payload, headers=headers).status_code, 409)
            self.assertEqual(self.client.get(path).get_json()['data']['policy']['mode'], 'observe')

if __name__=='__main__':unittest.main()
