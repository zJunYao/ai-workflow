def test_ledger_crud_filters_and_project_scope(client):
    url = '/api/ledger'
    data = {'project_id': 'f8tw', 'file_path': 'trunk/config/渠道_%/入口.lua', 'category': 'LUA',
            'summary': '保留渠道入口', 'related_rev': 42, 'created_by': '测试员'}
    response = client.post(url, json=data)
    assert response.status_code == 201, response.text
    row = response.json()
    assert row['source_merge_run_id'] is None
    assert client.post(url, json={**data, 'file_path': '../outside.lua'}).status_code == 422
    assert client.post(url, json={**data, 'category': 'UNKNOWN'}).status_code == 422
    assert client.get(url, params={'project_id': 'f8tw', 'category': 'LUA', 'q': '_%'}).json() == [row]
    assert not client.get(url, params={'project_id': 'f8tw', 'category': 'ART'}).json()
    assert not client.get(url, params={'project_id': 'f8vn'}).json()
    entry_url = f"{url}/{row['id']}"
    assert client.put(entry_url, json={**data, 'project_id': 'f8vn'}).status_code == 409
    edited = client.put(entry_url, json={**data, 'summary': '更新渠道入口', 'related_rev': None})
    assert edited.status_code == 200 and edited.json()['summary'] == '更新渠道入口'
    assert client.get(url, params={'project_id': 'f8tw', 'q': '更新渠道'}).json() == [edited.json()]
    assert client.delete(entry_url).status_code == 204
    assert client.delete(entry_url).status_code == 404
    assert not client.get(url, params={'project_id': 'f8tw'}).json()
