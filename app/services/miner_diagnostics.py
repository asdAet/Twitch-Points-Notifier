"""Read-only miner diagnostics, snapshots and bounded Docker/log helpers."""
import os
import select
import subprocess
import time

from app import config as cfg
from app import runtime
from app.domain.errors import Problem
from app.domain.logins import login_value
from app.infrastructure import docker as docker_runner
from app.infrastructure.miner_scripts import file_log_script

# Read only a bounded suffix of the miner's active DEBUG log.
FILE_LOG = file_log_script()


def safe_int(value, default):
    """int(value); return default for non-numeric or overflow values instead of raising."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def snapshots(login=None):
    from app.services import miner
    with miner.read_db() as (c, storage):
        sql = ("SELECT id,login,balance,balance_at,rewards_at,alerts "
               "FROM channels WHERE login<>''")
        args = ()
        if login:
            sql += ' AND login=? COLLATE NOCASE'
            args = (login_value(login),)
        ch = c.execute(sql + ' ORDER BY login', args).fetchall()
        result = []
        for row in ch:
            v = dict(row)
            v['alerts'] = bool(v['alerts'])
            v['rewards'] = [dict(r) for r in c.execute('''SELECT r.id,r.title,r.cost,r.enabled,r.present,
                r.paused,r.in_stock,(w.reward_id IS NOT NULL) AS tracked,w.fired FROM rewards r
                LEFT JOIN watches w ON w.channel_id=r.channel_id AND w.reward_id=r.id
                WHERE r.channel_id=? AND (r.present=1 OR w.reward_id IS NOT NULL)
                ORDER BY r.title COLLATE NOCASE''', (row['id'],))]
            for r in v['rewards']:
                for k in ('enabled', 'present', 'paused', 'in_stock', 'tracked'):
                    r[k] = bool(r[k])
                r['fired'] = bool(r['fired']) if r['fired'] is not None else None
            v['shortage'] = storage.shortage(c, row['id'], row['balance'], row['alerts'])
            result.append(v)
        return result


def diagnostics():
    from app.services import miner
    with miner.read_db() as (c, storage):
        status = storage.get(c, 'source_status', 'waiting')
        heartbeat = storage.get(c, 'heartbeat', '')
        if heartbeat:
            try:
                hb, interval = storage.heartbeat(c)
            except (TypeError, ValueError, OverflowError):
                status = 'collector_invalid_heartbeat'
            else:
                if not storage.heartbeat_fresh(hb, interval):
                    status = 'collector_stale'
        return {
            'source_status': status,
            'last_check': storage.get(c, 'last_check'),
            'last_data': storage.get(c, 'last_data'),
            'parse_errors': safe_int(storage.get(c, 'parse_errors', '0'), 0),
            'caught_up': storage.get_bool(c, 'caught_up', False),
            'scan_seq': safe_int(storage.get(c, 'scan_seq', '0'), 0),
            'outbox_count': c.execute('SELECT count(*) FROM outbox').fetchone()[0],
            'delete_result': storage.get(c, 'delete_result'),
            'log_retention_days': runtime.log_retention_days(),
        }


def online_status():
    from app.services import miner
    with miner.read_db() as (c, storage):
        now = time.time()
        running = (storage.get_bool(c, 'online_source_ok', False)
                   and storage.get(c, 'source_status') == 'ok'
                   and storage.get_bool(c, 'caught_up', False))
        if running:
            running = storage.heartbeat_ready(c, now)
        data = [dict(r) for r in c.execute(
            'SELECT login,state,observed_at FROM channel_online '
            'WHERE collected_at >= ? ORDER BY login',
            (now - cfg.ONLINE_STATUS_TTL_SECONDS,),
        )] if running else []
    return {'channels': data, 'source_ready': running}


def read_bounded(stream, limit, deadline):
    """Read raw fd/file ``stream`` incrementally until EOF; cap output and honor absolute ``deadline``.

    Raises ``Problem(503, ...)`` if output exceeds ``limit`` bytes;
    raises ``subprocess.TimeoutExpired`` if ``deadline`` (time.monotonic() seconds) is reached.
    """
    fd = stream if isinstance(stream, int) else stream.fileno()
    chunks = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(cmd='read_bounded', timeout=max(0.0, remaining))
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise subprocess.TimeoutExpired(cmd='read_bounded', timeout=remaining)
        data = os.read(fd, max(1, min(65536, limit - total + 1)))
        if not data:
            break
        chunks.append(data)
        total += len(data)
        if total > limit:
            raise Problem(503, cfg.ERR_OUTPUT_LIMIT.format(limit=limit))
    return b''.join(chunks)


def docker(*args, logs=False, limit=cfg.DOCKER_OUTPUT_LIMIT):
    # Docker-доступ ограничивается правами на docker.sock на хосте.
    # The shared infrastructure runner preserves the exact subprocess call shape
    # (argv prefix, captured stderr merge for logs, 30 s timeout, check=True).
    return docker_runner.command_output(*args, logs=logs, limit=limit)
