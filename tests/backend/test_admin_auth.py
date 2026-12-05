"""Exercise the actual application middleware with temporary SQLite/settings."""
import asyncio
import base64
import importlib
import json
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

from app import db, security


def basic(username='test-admin', password='test-only-password'):
    return b'Basic '+base64.b64encode(f'{username}:{password}'.encode('utf-8'))


@pytest.fixture
def request_app(monkeypatch):
    monkeypatch.setenv('ADMIN_USERNAME','test-admin')
    monkeypatch.setenv('ADMIN_PASSWORD','test-only-password')
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    monkeypatch.setattr(db,'engine',engine)
    SQLModel.metadata.create_all(engine)
    # main.init_db uses the patched temporary engine, never the live database.
    app=importlib.import_module('app.main').app
    if not any(getattr(route,'path',None)=='/api/future-admin-test' for route in app.routes):
        app.add_api_route('/api/future-admin-test',lambda:{'protected':True},methods=['GET'])

    def request(path='/',method='GET',authorization=None,duplicate=False):
        async def run():
            messages=[]
            async def receive():
                return {'type':'http.request','body':b'{}','more_body':False}
            async def send(message):
                messages.append(message)
            headers=[] if authorization is None else [(b'authorization',authorization)]
            if duplicate: headers+=headers
            url=urlsplit(path)
            await app({'type':'http','asgi':{'version':'3.0'},'http_version':'1.1','method':method,
                       'path':url.path,'query_string':url.query.encode(),'root_path':'','scheme':'http',
                       'headers':headers,'server':('test',80),'client':('test',1)},receive,send)
            start=next(m for m in messages if m['type']=='http.response.start')
            body=b''.join(m.get('body',b'') for m in messages if m['type']=='http.response.body')
            return start['status'],dict(start['headers']),body
        return asyncio.run(run())
    yield request
    engine.dispose()


@pytest.mark.parametrize('username,password',[(None,'secret'),('admin',None),('', 'secret'),('admin',''),('bad:name','secret')])
def test_missing_configuration_fails_closed(request_app,monkeypatch,username,password):
    for key,value in [('ADMIN_USERNAME',username),('ADMIN_PASSWORD',password)]:
        if value is None: monkeypatch.delenv(key,raising=False)
        else: monkeypatch.setenv(key,value)
    status,headers,body=request_app(authorization=basic())
    assert status==503 and headers[b'cache-control']==b'no-store'
    assert json.loads(body)=={'detail':'Administrative access is not configured'}
    assert request_app('/health')[0]==200
    assert request_app('/api/catalog/songs')[0]==200


@pytest.mark.parametrize('authorization',[None,b'Basic !!!!',b'Bearer token',b'Basic',
    b'Basic '+base64.b64encode(b'no-separator'),basic('wrong','test-only-password'),
    basic('test-admin','wrong'),basic('wrong','wrong')])
def test_missing_or_invalid_credentials(request_app,authorization):
    status,headers,body=request_app('/api/catalog/visibility',authorization=authorization)
    assert status==401 and headers[b'www-authenticate'].startswith(b'Basic ')
    assert headers[b'cache-control']==b'no-store'
    assert b'test-only-password' not in body


@pytest.mark.parametrize('path,method',[
    ('/','GET'),('/docs','GET'),('/redoc','GET'),('/openapi.json','GET'),
    ('/docs/oauth2-redirect','GET'),('/api/library/songs','GET'),
    ('/api/library/songs/1/versions','GET'),('/api/dashboard/stats','GET'),
    ('/api/validation/unresolved','GET'),('/api/validation/folders','GET'),
    ('/api/validation/resolve','POST'),('/api/validation/resolve-bulk','POST'),
    ('/api/validation/edit-metadata','POST'),('/api/catalog/visibility','GET'),
    ('/api/catalog/visibility','PUT'),('/api/catalog/visibility/versions','PUT'),
    ('/api/sync/preview','GET'),('/api/sync/execute','POST'),
    ('/health','HEAD'),('/health','POST'),('/api/catalog/songs','OPTIONS'),
    ('/api/catalog/songs/','GET'),('/api/future-admin-test','GET'),('/unknown','GET'),
])
def test_all_non_allowlisted_routes_are_protected(request_app,path,method):
    assert request_app(path,method)[0]==401


@pytest.mark.parametrize('path',['/','/docs','/redoc','/openapi.json','/api/library/songs',
                                '/api/catalog/visibility','/api/future-admin-test'])
def test_valid_credentials_preserve_access(request_app,path):
    assert request_app(path,authorization=basic())[0]==200


def test_public_access_does_not_require_or_validate_credentials(request_app):
    assert security.PUBLIC_ROUTES=={('GET','/api/catalog/songs'),('GET','/health')}
    for path in ['/health','/api/catalog/songs?search=anything&limit=1']:
        assert request_app(path)[0]==200
        assert request_app(path,authorization=basic('wrong','wrong'))[0]==200


def test_duplicate_auth_headers_are_rejected(request_app):
    assert request_app(authorization=basic(),duplicate=True)[0]==401


def test_both_credential_comparisons_are_constant_time(request_app,monkeypatch):
    compare=Mock(wraps=security.compare_digest)
    monkeypatch.setattr(security,'compare_digest',compare)
    assert request_app(authorization=basic('wrong','wrong'))[0]==401
    assert compare.call_count==2
    assert all(isinstance(value,bytes) for call in compare.call_args_list for value in call.args)


def test_utf8_credentials_and_password_colons(request_app,monkeypatch):
    monkeypatch.setenv('ADMIN_USERNAME','beheerder-é')
    monkeypatch.setenv('ADMIN_PASSWORD','veilig:geheim-é')
    assert request_app('/api/future-admin-test',authorization=basic('beheerder-é','veilig:geheim-é'))[0]==200
