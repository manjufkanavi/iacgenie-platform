import urllib.request, urllib.parse, json, subprocess

# Get admin token
access_token = ''  # empty => the dev-group step below skips itself
data = urllib.parse.urlencode({
    'grant_type': 'password',
    'username': 'admin',
    'password': 'ZwbDpB6RJkYRvGSfskSBdP4HjrFqZDdk'
}).encode()

req = urllib.request.Request('http://127.0.0.1:8083/auth/realms/master/protocol/openid-connect/token', data=data)
try:
    resp = urllib.request.urlopen(req)
    token_data = json.loads(resp.read())
    access_token = token_data.get('access_token', '')
    print('Token acquired:', access_token[:20] + '...')
    
    # List existing clients
    req2 = urllib.request.Request('http://127.0.0.1:8083/auth/admin/realms/iacgenie/clients',
                                  headers={'Authorization': 'Bearer ' + access_token})
    resp2 = urllib.request.urlopen(req2)
    clients = json.loads(resp2.read())
    print('\nExisting clients:')
    for c in clients:
        print(f"  {c['clientId']} → redirect: {c.get('redirectUris', 'N/A')}")
except Exception as e:
    print(f'Error: {e}')


# ============================================================================
# F8.7 - dev-realm groups for the IdP group -> role mapping
# ----------------------------------------------------------------------------
# The platform maps IdP groups onto canonical app roles from ITS OWN database
# (migration 045; edited under Settings -> SSO or POST /api/idp-mappings).
# Creating a group here grants NOTHING on its own - it only gives an operator
# something to map, and org membership in the app DB still decides who may do
# what. Idempotent: an existing group is reported, never duplicated.
#
# REPO FILE ONLY. Running this talks to the Keycloak on 127.0.0.1:8083 above;
# invoke it deliberately against a DEV realm, never against production.
KC_BASE = 'http://127.0.0.1:8083/auth'
DEV_REALM = 'iacgenie'
DEV_GROUPS = [
    'iacgenie-owners',   # suggested role: owner
    'iacgenie-admins',   # suggested role: admin
    'iacgenie-members',  # suggested role: member
    'iacgenie-viewers',  # suggested role: viewer
]


def ensure_dev_groups(base_url, token, realm):
    """Create the dev groups the mapping feature expects (idempotent)."""
    headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}
    for name in DEV_GROUPS:
        search = urllib.parse.quote(name)
        req = urllib.request.Request(
            f'{base_url}/admin/realms/{realm}/groups?briefRepresentation=true&search={search}',
            headers=headers,
        )
        try:
            existing = json.loads(urllib.request.urlopen(req).read())
        except Exception as exc:
            print(f'  [WARN] could not list groups for {name!r}: {exc}')
            continue
        if any(g.get('name') == name for g in existing):
            print(f'  [OK] group {name!r} already exists')
            continue
        create = urllib.request.Request(
            f'{base_url}/admin/realms/{realm}/groups',
            data=json.dumps({'name': name}).encode(),
            headers=headers,
        )
        try:
            urllib.request.urlopen(create)
            print(f'  [OK] created group {name!r}')
        except Exception as exc:
            print(f'  [WARN] could not create group {name!r}: {exc}')


print('\nDev-realm groups (F8.7 IdP group -> role mapping):')
if access_token:
    ensure_dev_groups(KC_BASE, access_token, DEV_REALM)
    print('  Reminder: a group only SUGGESTS a role once an admin records the mapping.')
else:
    print('  Skipped - no admin token acquired.')
