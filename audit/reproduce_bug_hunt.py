from typing import Annotated
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import base64
from pydantic import BaseModel, field_validator
from fastapi.testclient import TestClient
from semblance import SemblanceAPI, ComputedFrom
from semblance_databricks import DatabricksMock, DatabricksMockConfig
from semblance_foundry import FoundryMock

class Empty(BaseModel): pass
class Item(BaseModel): value: int = 1

def test_nested_computed():
    class Inner(BaseModel):
        value: int
        doubled: Annotated[int, ComputedFrom(('value',), lambda x: x*2)]
    class Outer(BaseModel): inner: Inner
    api = SemblanceAPI(seed=42)
    api.get('/nested', input=Empty, output=Outer)(lambda: None)
    try:
        TestClient(api.as_fastapi()).get('/nested')
    except KeyError as exc:
        print('nested_computed:', repr(exc)); return
    raise AssertionError('Expected missing dependency error')

def test_validator():
    class Input(BaseModel):
        id: int = 1
        @field_validator('id')
        @classmethod
        def positive(cls, value):
            if value < 0: raise ValueError('must be positive')
            return value
    api = SemblanceAPI()
    api.get('/items/{id}', input=Input, output=Item)(lambda: None)
    client = TestClient(api.as_fastapi(), raise_server_exceptions=False)
    r = client.get('/items/-1')
    assert r.status_code == 500
    print('path_validator:', r.status_code, r.text)

def test_limiter():
    def client():
        api = SemblanceAPI()
        api.get('/isolated', input=Empty, output=Item, rate_limit=1)(lambda: None)
        return TestClient(api.as_fastapi())
    with patch('semblance.rate_limit.time.monotonic', return_value=100):
        statuses = [client().get('/isolated').status_code for _ in range(2)]
    assert statuses == [200,429]
    print('independent_apps_rate_limit:', statuses)

def test_fixture_loss():
    for cls, collection in [(DatabricksMock, 'jobs'), (FoundryMock, 'ontologies')]:
        mock = cls().load_bundled_fixture()
        before = len(getattr(mock.state, collection))
        try: mock.load_fixture('/nonexistent/audit-fixture.json')
        except FileNotFoundError: pass
        after = len(getattr(mock.state, collection))
        assert before > 0 and after == 0
        print('failed_fixture_load:', cls.__name__, before, '->', after)

def test_dbfs_partial_write():
    with TemporaryDirectory() as directory:
        Path(directory, 'blocked').write_text('existing file')
        mock = DatabricksMock(DatabricksMockConfig(dbfs_temp_dir=directory))
        client = TestClient(mock.as_fastapi(), raise_server_exceptions=False)
        before = mock.state.revision
        r = client.post('/api/2.0/dbfs/put', json={'path':'/blocked/child','contents':base64.b64encode(b'new').decode()})
        read = client.get('/api/2.0/dbfs/read', params={'path':'/blocked/child'})
        assert r.status_code == 500 and read.status_code == 200
        assert mock.state.revision == before
        print('failed_dbfs_write:', r.status_code, 'read:', read.json(), 'revision:', before, mock.state.revision)

def test_malformed_json():
    client = TestClient(DatabricksMock().as_fastapi(), raise_server_exceptions=False)
    r = client.post('/api/2.2/jobs/create', content=b'\xff', headers={'Content-Type':'application/json'})
    assert r.status_code == 500
    print('invalid_json_encoding:', r.status_code, r.text)

if __name__ == '__main__':
    for test in (test_nested_computed, test_validator, test_limiter, test_fixture_loss, test_dbfs_partial_write, test_malformed_json):
        test()

def test_invalid_foundry_filter():
    client = TestClient(FoundryMock().load_bundled_fixture().as_fastapi())
    r = client.post('/api/v2/ontologies/acme/objects/Employee/search', json={'where': {'type':'and','value':['not a clause']}})
    assert r.status_code == 200 and len(r.json()['data']) > 0
    print('invalid_foundry_filter:', r.status_code, len(r.json()['data']), 'rows')

def test_export_delete_failure():
    from semblance.export import export_fixtures
    import json
    api = SemblanceAPI()
    api.delete('/protected/{id}', input=Empty, bearer_tokens=['secret'])(lambda: None)
    app = api.as_fastapi()
    assert TestClient(app).delete('/protected/1').status_code == 401
    with TemporaryDirectory() as directory:
        export_fixtures(app, directory)
        result = json.loads(Path(directory,'protected_id_DELETE.json').read_text())
        assert result == {'status':204}
        print('export_failed_delete:', result)

if __name__ == '__main__':
    test_invalid_foundry_filter()
    test_export_delete_failure()
