"""Public MCP surface and database boundary for the diagnostics-only branch."""

import asyncio
from contextlib import closing
import sqlite3

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from indi_allsky.mcp.diagnostics import Diagnostics
from indi_allsky.mcp.server import create_mcp_server, main
from indi_allsky.mcp_policy import disabled


def enabled_server(snapshot, camera_id):
    policy = dict(disabled(), ENABLE=True, CAPTURE="read", PRESENTATION="read")
    return create_mcp_server(snapshot, camera_id, policy_reader=lambda: policy)


MEDIA = {
    'timelapse': 'video', 'mini_timelapse': 'minivideo', 'keogram': 'keogram',
    'startrails': 'startrail', 'startrails_video': 'startrailvideo',
}


def seed(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE config(data);
            INSERT INTO config VALUES ('SECRET_API_KEY');
            CREATE TABLE image(id INTEGER PRIMARY KEY, camera_id, createDate, stars,
                               sqm, adu, exposure, gain, filename, data);
            INSERT INTO image VALUES
              (1,1,'2026-12-22 23:59:59',NULL,NULL,41,8,1,'/private','SECRET_TOKEN'),
              (2,1,'2026-12-23 00:00:01',0,18.2,54.1,10,2,'/private','SECRET_LOCATION'),
              (3,2,'2026-12-23 00:00:02',88,17,42,4,2,'/other','SECRET_OTHER');
            CREATE TABLE darkframe(camera_id, active, filename, exposure, gain, binmode, bitdepth);
            INSERT INTO darkframe(camera_id,active,filename) VALUES (1,1,'/hidden'),(1,0,'/hidden'),(2,1,'/other');
        """)
        for table in MEDIA.values():
            db.execute(f"CREATE TABLE {table}(id, camera_id, dayDate, night, success, frames, filename, createDate)")
            db.execute(f"INSERT INTO {table} VALUES (1,1,'2026-12-22',1,1,241,'/private','2026-12-23 06:05:00')")
            db.execute(f"INSERT INTO {table} VALUES (2,2,'2026-12-23',1,0,0,'/other',NULL)")
        db.commit()


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / 'fixture #1?.sqlite'
    seed(path)
    return path


def call(server, name, **args):
    reply = asyncio.run(server.call_tool(name, args))
    assert not reply.is_error
    for marker in ('SECRET', '/private', '/hidden', '/other', 'filename', 'latitude', 'password'):
        assert marker not in reply.model_dump_json()
    return reply.structured_content


def test_inventory_and_denials(snapshot):
    server = enabled_server(snapshot, 1)
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == {
        'query_image_history', 'audit_dark_library', 'query_media_catalog'}
    for tool in tools:
        assert set(tool.input_schema['properties']) <= {'limit', 'media_type'}
    for method in (server.list_resources, server.list_resource_templates, server.list_prompts):
        assert asyncio.run(method()) == []
    before = snapshot.read_bytes()
    for name in ('get_config', 'update_config', 'rollback_config', 'cancel_task',
                 'set_capture_pause', 'backup_database', 'generate_timelapse',
                 'get_system_logs', 'update_orbital_elements', 'query_air_traffic'):
        with pytest.raises(ToolError, match='ACCESS_DENIED'):
            asyncio.run(server.call_tool(name, {}))
    for extra in ('camera_id', 'config', 'filename', 'database', 'sql'):
        with pytest.raises(ToolError, match='INVALID_ARGUMENTS'):
            asyncio.run(server.call_tool('query_image_history', {extra: 2}))
    for transport in ('sse', 'streamable-http'):
        with pytest.raises(ValueError):
            server.run(transport=transport)
    assert snapshot.read_bytes() == before


def test_projections(snapshot):
    server = enabled_server(snapshot, 1)
    reply = call(server, 'query_image_history')
    assert reply['dataset'] == 'synthetic' and 'relative brightness' in reply['timestamp_semantics']
    assert reply['source'] == 'static_snapshot' and reply['camera_id'] == 1
    assert reply['freshness'] == 'snapshot age unknown' and reply['latest_image_age_seconds'] is None
    assert reply['queried_at_utc'].endswith('+00:00')
    rows = reply['result']
    assert rows == [
        dict(timestamp='2026-12-23T00:00:01', stars=0, jsqm_relative=18.2, adu=54.1, exposure=10, gain=2),
        dict(timestamp='2026-12-22T23:59:59', stars=None, jsqm_relative=None, adu=41, exposure=8, gain=1)]
    assert call(server, 'query_image_history', limit=1)['result'] == rows[:1]
    assert call(server, 'audit_dark_library')['result'] == dict(total=2, active=1, truncated=False, groups=[dict(
        exposure_seconds=None, gain=None, binning=None, bits=None, total=2, active=1)])
    for name in MEDIA:
        assert call(server, 'query_media_catalog', media_type=name)['result'] == [
            dict(day_date='2026-12-22', night=True, success=True, frames=241, media_type=name,
                 generation_record_local="2026-12-23T06:05:00", publication="unknown")]
    empty = enabled_server(snapshot, 3)
    assert call(empty, 'audit_dark_library')['result'] == dict(total=0, active=0, truncated=False, groups=[])
    assert call(empty, 'query_image_history')['result'] == []


def test_invalid_values_never_echo(snapshot):
    with closing(sqlite3.connect(snapshot)) as db:
        db.execute("UPDATE image SET stars='SECRET', sqm='SECRET', createDate='SECRET'")
        db.execute("UPDATE video SET dayDate='SECRET', frames='SECRET', success='SECRET'")
        db.commit()
    server = enabled_server(snapshot, 1)
    assert call(server, 'query_image_history')['result'][0]['timestamp'] is None
    assert call(server, 'query_media_catalog', media_type='timelapse')['result'][0]['frames'] is None


def test_limits(snapshot):
    server = enabled_server(snapshot, 1)
    for limit in (-1, 0, 101, True, '5', None):
        with pytest.raises(ToolError):
            asyncio.run(server.call_tool('query_image_history', {'limit': limit}))
    with pytest.raises(ToolError):
        asyncio.run(server.call_tool('query_media_catalog', {'media_type': 'config'}))
    with closing(sqlite3.connect(snapshot)) as db:
        db.executemany('INSERT INTO image(camera_id) VALUES (?)', [(1,)] * 101)
        db.commit()
    assert len(call(server, 'query_image_history', limit=100)['result']) == 100


def test_read_only_and_column_permissions(snapshot):
    with closing(Diagnostics(snapshot, 1)._connect()) as db:
        for sql in ('DELETE FROM image', 'CREATE TABLE extra(x)', 'PRAGMA query_only=OFF',
                    'SELECT data FROM config', 'SELECT filename FROM image',
                    "ATTACH DATABASE ':memory:' AS other"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute(sql)
        db.set_authorizer(None)
        assert db.execute('PRAGMA query_only').fetchone() == (1,)
        db.execute('PRAGMA query_only=OFF')
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('DELETE FROM image')


def test_redacted_errors(snapshot):
    reader = Diagnostics(snapshot, 1)
    snapshot.unlink()
    with pytest.raises(ToolError, match='^Diagnostic data unavailable$'):
        reader.history(1)
    assert not snapshot.exists()


@pytest.mark.parametrize('argument', ['--host', '--port', '--transport'])
def test_no_network_options(snapshot, monkeypatch, argument):
    monkeypatch.setattr('sys.argv', ['launcher', '--database', str(snapshot),
                                   '--camera-id', '1', argument, 'sse'])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2


def test_invalid_camera_and_untrusted_schema(snapshot):
    for invalid in (0, -1, True, 2**63):
        with pytest.raises(ValueError):
            create_mcp_server(snapshot, invalid)
    with closing(sqlite3.connect(snapshot)) as db:
        db.execute('ALTER TABLE image RENAME TO old_image')
        db.execute('CREATE VIEW image AS SELECT id, camera_id, createDate, stars, sqm, '
                   'adu, exposure, gain FROM old_image')
    with pytest.raises(ToolError, match='^Diagnostic data unavailable$'):
        Diagnostics(snapshot, 1).history(5)


def test_network_guard():
    import socket
    from indi_allsky.mcp.server import _offline
    for event, args in [('socket.__new__', (None, socket.AF_INET6)),
                        ('socket.__new__', (None, socket.AF_INET)),
                        ('socket.connect', ()), ('socket.bind', ()), ('socket.getaddrinfo', ())]:
        with pytest.raises(PermissionError):
            _offline(event, args)


def test_no_wal_or_sidecar_creation(snapshot):
    with closing(sqlite3.connect(snapshot)) as db:
        assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
    before = list(snapshot.parent.iterdir())
    with pytest.raises(ValueError, match='standalone'):
        create_mcp_server(snapshot, 1)
    assert list(snapshot.parent.iterdir()) == before


def test_query_work_bound(snapshot):
    # A large unindexed relation must fail closed even with a small result limit.
    with closing(sqlite3.connect(snapshot)) as db:
        db.execute('''WITH RECURSIVE nums(n) AS (
            VALUES(1) UNION ALL SELECT n+1 FROM nums WHERE n<700000
        ) INSERT INTO image(camera_id,createDate) SELECT 1,n FROM nums''')
        db.commit()
    with pytest.raises(ToolError, match='^Diagnostic data unavailable$'):
        Diagnostics(snapshot, 1).history(1)


def test_direct_mode_requires_protected_wal(snapshot):
    with pytest.raises(ValueError, match="Restricted WAL"):
        Diagnostics(snapshot, 1, direct=True)
    with closing(sqlite3.connect(snapshot)) as db:
        assert db.execute("pragma journal_mode=WAL").fetchone()[0] == "wal"
        with pytest.raises(ValueError, match="Restricted WAL"):
            Diagnostics(snapshot, 1, direct=True)


def test_policy_failure_denies_inventory_and_calls(snapshot):
    def unavailable():
        raise RuntimeError("SECRET")

    server = create_mcp_server(snapshot, 1, policy_reader=unavailable)
    assert not asyncio.run(server.list_tools())
    with pytest.raises(ToolError, match="ACCESS_DENIED"):
        call(server, 'audit_dark_library')
