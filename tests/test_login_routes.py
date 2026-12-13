"""Real /login route behaviour, in an isolated subprocess (no MagicMock pollution)."""
import os
import subprocess
import sys
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SCRIPT = textwrap.dedent('''
    import re, sys
    import app as m
    a = m.app
    a.config["WTF_CSRF_ENABLED"] = True
    import db, auth
    db.create_user("zed", auth.hash_password("pw-123456"), role="user")
    c = a.test_client()
    html = c.get("/login?next=/x").get_data(as_text=True)
    assert "Sign in" in html and "csrf_token" in html
    assert "Jellyfin" not in html            # default off
    assert c.post("/login", data={"username": "zed", "password": "pw-123456"}).status_code == 400  # CSRF
    tok = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    r = c.post("/login", data={"username": "zed", "password": "pw-123456", "csrf_token": tok, "next": "//evil.com"})
    assert r.status_code == 302 and r.headers["Location"] == "/", r.headers["Location"]
    with c.session_transaction() as s:
        assert s.get("user_id")
    # disabled user loses the session on next request
    db.update_user(db.get_user_by_username("zed")["id"], enabled=0)
    assert c.get("/ui/api/session").status_code in (401, 302)
    # limiter keyed per client via trusted proxy X-Real-IP
    codes = []
    for i in range(7):
        c2 = a.test_client()
        h = c2.get("/login").get_data(as_text=True)
        t = re.search(r'name="csrf_token" value="([^"]+)"', h).group(1)
        codes.append(c2.post("/login", data={"username": "zed", "password": "bad", "csrf_token": t},
                             environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
                             headers={"X-Real-IP": "203.0.113.9"}).status_code)
    assert codes[-1] == 429 and codes[0] == 302, codes
    c3 = a.test_client(); h = c3.get("/login").get_data(as_text=True)
    t = re.search(r'name="csrf_token" value="([^"]+)"', h).group(1)
    assert c3.post("/login", data={"username": "zed", "password": "bad", "csrf_token": t},
                   environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
                   headers={"X-Real-IP": "203.0.113.77"}).status_code == 302
    print("OK")
''')


def test_login_route_end_to_end(tmp_path):
    env = dict(os.environ, DB_PATH=str(tmp_path / "t.db"), AUTH_ENABLED="true",
               AUTH_SESSION_SECRET="s" * 40, TORBOX_API_KEY="x", MEDIA_PATH=str(tmp_path),
               SPORE_MEDIA_PATH=str(tmp_path), LITE_MODE="true", INSECURE_ALLOW_ANON="false",
               TRUSTED_PROXY_NETWORKS="127.0.0.0/8")
    env.pop("JELLYFIN_LOGIN_ENABLED", None)
    r = subprocess.run([sys.executable, "-c", SCRIPT], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-800:] + r.stderr[-1500:]


def test_enabled_household_login_and_compat_boundary(tmp_path):
    script = r'''
import re
from unittest.mock import Mock
import app as m
import auth, db, jellyfin_login, seerr_compat, config
admin = db.create_user("owner", "disabled", role="admin")
member = db.create_user("member", "disabled", role="user")
db.link_external_identity(admin, "jellyfin", "1"*32, "2"*32)
db.link_external_identity(member, "jellyfin", "1"*32, "3"*32)
db.link_external_identity(admin, "proxy", "https://identity.example", "owner-subject")
db.link_external_identity(admin, "oidc", "https://identity.example/oidc/", "owner-oidc-subject")
assert db.upsert_oidc_user("renamed-owner", role="admin", issuer="https://identity.example/oidc/", subject="owner-oidc-subject") == admin
separate = db.upsert_oidc_user("owner", role="user", issuer="https://identity.example/oidc/", subject="different-subject")
assert separate != admin and db.get_user(admin)["role"] == "admin"
db.update_user(separate, enabled=0)
try:
    db.upsert_oidc_user("owner", role="admin", issuer="https://identity.example/oidc/", subject="different-subject")
    raise AssertionError("disabled OIDC account accepted")
except ValueError:
    pass

db.add_favorite_actor(member, 12, 'Pending actor')
db.add_favorite_actor(admin, 13, 'Approved actor')
assert [a['person_id'] for a in db.get_all_favorite_actors()]==[13]
import mdblist
assert mdblist.sync_auto_request({**db.get_user(member),'mdblist_api_key':'synthetic-key','mdblist_list_ids':'1'})==0
from plugins.trakt import trakt_api
assert trakt_api.auto_request_watchlist(member, 'synthetic-token')==0

logouts=[]
def fake_post(url, **kwargs):
    if url.endswith('/Sessions/Logout'):
        logouts.append(kwargs)
        return Mock(status_code=204)
    assert kwargs['json'] == {'Username':'member','Pw':'synthetic-password'}
    assert kwargs['allow_redirects'] is False
    return Mock(status_code=200, json=lambda: {'ServerId':'1'*32,
        'AccessToken':'synthetic-ephemeral-token', 'User':{'Id':'3'*32,'Name':'member',
        'Policy':{'IsDisabled':False,'IsAdministrator':True}}})
jellyfin_login.requests.post = fake_post
c=m.app.test_client()
html=c.get('/login',base_url='https://requests.example').get_data(as_text=True)
assert 'Sign in with Jellyfin' in html
token=re.search(r'name="csrf_token" value="([^"]+)"',html).group(1)
r=c.post('/login', base_url='https://requests.example', headers={'Referer':'https://requests.example/login'}, data={'method':'jellyfin',
    'username':'member','password':'synthetic-password','csrf_token':token})
assert r.status_code==302 and len(logouts)==1, (r.status_code,r.get_data(as_text=True))
with c.session_transaction(base_url='https://requests.example') as s:
    assert s['user_id']==member and s['role']=='user'
    assert 'synthetic-password' not in str(dict(s)) and 'synthetic-ephemeral-token' not in str(dict(s))
db.create_user_request(admin,'tt1234567',42,'movie','Owner title',status='approved')
mine=db.create_user_request(member,'tt7654321',43,'movie','Member title')
db.add_to_watchlist(admin,'tt1234567',42,'movie','Owner title')
db.add_to_watchlist(member,'tt7654321',43,'movie','Member title')
assert [x['id'] for x in c.get('/ui/api/user-requests',base_url='https://requests.example').json['items']]==[mine]
assert [x['title'] for x in c.get('/ui/api/watchlist',base_url='https://requests.example').json['items']]==['Member title']
for path in ['/ui/api/users','/ui/api/settings','/ui/api/requests/failed','/ui/api/stats','/ui/api/backups']:
    assert c.get(path,base_url='https://requests.example').status_code==403,path
unsigned={'X-Authentik-Username':'owner','X-Authentik-Uid':'owner-subject'}
users_before=len(db.list_users())
headers={**unsigned,'X-Mycelium-Proxy-Secret':'r'*40}
# The proxy's address and the right Host are not enough: without the router's secret the identity is ignored.
for bad in [unsigned,{**unsigned,'X-Mycelium-Proxy-Secret':'r'*39},{**unsigned,'X-Mycelium-Proxy-Secret':''}]:
    assert m.app.test_client().get('/ui/api/session',headers=bad,base_url='https://admin.example').status_code==401
forged={**unsigned,'X-Authentik-Uid':'forged-subject'}
assert m.app.test_client().get('/ui/api/session',headers=forged,base_url='https://admin.example').status_code==401
assert len(db.list_users())==users_before
# With the secret, a path that unauthenticated routers also forward still signs nobody in.
signed_forged={'X-Authentik-Username':'intruder','X-Authentik-Uid':'forged-subject','X-Mycelium-Proxy-Secret':'r'*40}
for path in ['/webhook','/webhook/x','/torbox-webhook','/health','/healthz','/stream/x','/spore-stream/x','/spore-nfs/tree','/assets/x','/static/x']:
    m.app.test_client().get(path,headers=signed_forged,base_url='https://admin.example')
    m.app.test_client().post(path,headers=signed_forged,base_url='https://admin.example')
assert len(db.list_users())==users_before
anonymous=m.app.test_client()
assert anonymous.get('/ui/api/session',headers=headers,base_url='https://requests.example').status_code==401
assert anonymous.get('/ui/api/session',headers=headers,base_url='https://admin.example',environ_overrides={'REMOTE_ADDR':'203.0.113.8'}).status_code==401
proxied=m.app.test_client()
assert proxied.get('/ui/api/session',headers=headers,base_url='https://admin.example').json['user']['id']==admin
collision=m.app.test_client()
different={**headers,'X-Authentik-Uid':'unlinked-subject'}
who=collision.get('/ui/api/session',headers=different,base_url='https://admin.example').json['user']
assert who['id']!=admin and who['role']=='user'
assert proxied.get('/api/v1/request',base_url='https://admin.example').status_code==401
assert anonymous.get('/api/v1/unknown',headers={'Accept':'application/json'}).status_code==401
assert anonymous.get('/api/v1/status').status_code==200
kicks=[]
m._kick_off_processing=lambda *args: kicks.append(args)
m.tmdb.details=lambda *args: {'title':'Synthetic movie','imdb_id':'tt0009999'}
key={'X-Api-Key':'synthetic-api-key'}
body={'mediaType':'movie','mediaId':999}
assert anonymous.post('/api/v1/request',headers=key,json=body).status_code==201
assert anonymous.post('/api/v1/request',headers=key,json=body).status_code==200
assert len(kicks)==1
assert anonymous.post('/api/v1/request',json=body).status_code==401
db.update_user(member,enabled=0)
assert c.get('/ui/api/session',base_url='https://requests.example').status_code==401
print('OK')
'''
    env = {"PATH": os.environ.get("PATH", ""), "DB_PATH": str(tmp_path / "enabled.db"),
           "AUTH_ENABLED": "true", "AUTH_SESSION_SECRET": "s" * 40, "TORBOX_API_KEY": "test",
           "MEDIA_PATH": str(tmp_path), "SPORE_MEDIA_PATH": str(tmp_path), "LITE_MODE": "true",
           "INSECURE_ALLOW_ANON": "false", "TRUSTED_PROXY_NETWORKS": "127.0.0.1/32",
           "TRUSTED_PROXY_AUTH": "true", "TRUSTED_PROXY_AUTH_HOSTS": "admin.example",
           "TRUSTED_PROXY_USER_HEADER": "X-Authentik-Username",
           "TRUSTED_PROXY_SUBJECT_HEADER": "X-Authentik-Uid",
           "TRUSTED_PROXY_IDENTITY_NAMESPACE": "https://identity.example",
           "TRUSTED_PROXY_SECRET": "r" * 40,
           "JELLYFIN_URL": "http://jellyfin.example", "JELLYFIN_LOGIN_ENABLED": "true",
           "JELLYFIN_AUTH_SERVER_ID": "1" * 32, "SEERR_COMPAT_ENABLED": "true",
           "SEERR_API_KEY": "synthetic-api-key", "SEERR_COMPAT_USER_ID": "1"}
    result = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and "OK" in result.stdout, result.stdout[-500:] + result.stderr[-2000:]


def test_no_usable_secret_refuses_every_proxy_identity(tmp_path):
    """DESK-38-01. Proxy sign-in switched on with no usable secret must refuse, not fall open:
    a client that sends no secret header, or an empty one, then "matches" an empty secret."""
    script = r'''
import os
import app as m
import auth, db
admin = db.create_user("owner", "disabled", role="admin")
db.link_external_identity(admin, "proxy", "https://identity.example", "owner-subject")
linked = {'X-Authentik-Username': 'owner', 'X-Authentik-Uid': 'owner-subject'}
fresh = {'X-Authentik-Username': 'newcomer', 'X-Authentik-Uid': 'newcomer-subject'}
folder = os.environ['SCRATCH']
def source(env=None, file=None):
    os.environ.pop('TRUSTED_PROXY_SECRET', None); os.environ.pop('TRUSTED_PROXY_SECRET_FILE', None)
    if env is not None: os.environ['TRUSTED_PROXY_SECRET'] = env
    if file is not None: os.environ['TRUSTED_PROXY_SECRET_FILE'] = file
def write(name, text):
    path = os.path.join(folder, name)
    with open(path, 'w') as handle: handle.write(text)
    return path
unreadable = write('unreadable', 'f' * 40); os.chmod(unreadable, 0)
states = {
    'unset': dict(),
    'empty': dict(env=''),
    'whitespace': dict(env='   \t '),
    '31 characters': dict(env='r' * 31),
    'missing file': dict(file=os.path.join(folder, 'absent')),
    'empty file': dict(file=write('empty', '')),
    'whitespace file': dict(file=write('blank', ' \n')),
    '31-character file': dict(file=write('short', 'f' * 31 + '\n')),
    'folder as file': dict(file=folder),
    'file over 4096': dict(file=write('long', 'f' * 4097)),
    # a file that cannot be used never falls back to the environment value
    'bad file beside a good environment value': dict(env='r' * 40, file=write('short2', 'x')),
}
if os.geteuid() != 0:          # root reads through mode 0
    states['unreadable file'] = dict(file=unreadable)
sends = {'no header': {}, 'empty header': {'X-Mycelium-Proxy-Secret': ''}, 'blank header': {'X-Mycelium-Proxy-Secret': ' '},
         'the short value itself': {'X-Mycelium-Proxy-Secret': 'r' * 31}, 'a guess': {'X-Mycelium-Proxy-Secret': 'g' * 40}}
before = len(db.list_users())
for state, how in states.items():
    source(**how)
    for sent, extra in sends.items():
        for identity in (linked, fresh):
            got = m.app.test_client().get('/ui/api/session', headers={**identity, **extra}, base_url='https://admin.example')
            assert got.status_code == 401, (state, sent, identity['X-Authentik-Username'], got.status_code)
    assert len(db.list_users()) == before, state
assert db.get_user_by_username('newcomer') is None
# The same requests do sign in once a usable secret is configured and sent: the refusals above are the secret's doing.
source(env='r' * 40)
ok = {'X-Mycelium-Proxy-Secret': 'r' * 40}
assert m.app.test_client().get('/ui/api/session', headers={**linked, **ok}, base_url='https://admin.example').json['user']['id'] == admin
source(file=write('good', 'f' * 40 + '\n'))
assert m.app.test_client().get('/ui/api/session', headers={**linked, **ok}, base_url='https://admin.example').status_code == 401
assert m.app.test_client().get('/ui/api/session', headers={**linked, 'X-Mycelium-Proxy-Secret': 'f' * 40}, base_url='https://admin.example').json['user']['id'] == admin
assert len(db.list_users()) == before
# One request decides once. Replace the secret between the sign-in and the account lookup: the request
# must not end up half proxy, half username. 'boss' is a native admin; the caller is a proxy user who
# merely has the same name.
boss = db.create_user("boss", "disabled", role="admin")
caller = {'X-Authentik-Username': 'boss', 'X-Authentik-Uid': 'someone-else', 'X-Mycelium-Proxy-Secret': 'f' * 40}
real, reads = auth._proxy_secret, []
def rotating():
    reads.append(1)
    return real() if len(reads) == 1 else 'n' * 40
auth._proxy_secret = rotating
got = m.app.test_client().get('/ui/api/session', headers=caller, base_url='https://admin.example')
auth._proxy_secret = real
assert len(reads) == 1, reads                                   # asked once, however often the request needs the answer
assert got.status_code == 200 and got.json['user']['id'] != boss and got.json['user']['role'] == 'user', got.json
# And if a second decision ever did differ, the username is still not a way in.
answers = iter(['boss'])
real_user = auth._proxy_user
auth._proxy_user = lambda: next(answers, None)
client = m.app.test_client()
got = client.get('/ui/api/session', headers=caller, base_url='https://admin.example')
auth._proxy_user = real_user
assert got.status_code == 401, got.json
with client.session_transaction() as kept:
    assert not kept.get('user_id') and not kept.get('user')
assert db.get_user(boss)['role'] == 'admin'
print('OK')
'''
    scratch = tmp_path / "secrets"
    scratch.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "DB_PATH": str(tmp_path / "nosecret.db"), "SCRATCH": str(scratch),
           "AUTH_ENABLED": "true", "AUTH_SESSION_SECRET": "s" * 40, "TORBOX_API_KEY": "test",
           "MEDIA_PATH": str(tmp_path), "SPORE_MEDIA_PATH": str(tmp_path), "LITE_MODE": "true",
           "INSECURE_ALLOW_ANON": "false", "TRUSTED_PROXY_NETWORKS": "127.0.0.1/32",
           "TRUSTED_PROXY_AUTH": "true", "TRUSTED_PROXY_AUTH_HOSTS": "admin.example",
           "TRUSTED_PROXY_USER_HEADER": "X-Authentik-Username",
           "TRUSTED_PROXY_SUBJECT_HEADER": "X-Authentik-Uid",
           "TRUSTED_PROXY_IDENTITY_NAMESPACE": "https://identity.example"}
    result = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and "OK" in result.stdout, result.stdout[-500:] + result.stderr[-2000:]
