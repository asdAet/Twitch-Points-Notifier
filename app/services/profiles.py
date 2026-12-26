"""Channel-profile persistence. Call operations under the shared profile lock."""
import fcntl
import json
import os
import sqlite3
from contextlib import contextmanager

from app.infrastructure import run_file
from app.infrastructure.storage import Storage
from app.services import miner
from app import config as cfg
from app.services import profile_model as model

LOCKFILE = os.path.join(os.path.dirname(miner.DB), '.channel-profiles.lock')
JOURNAL = os.path.join(os.path.dirname(miner.DB), '.channel-profiles-recovery.json')

@contextmanager
def lock():
    os.makedirs(os.path.dirname(LOCKFILE), exist_ok=True)
    fd = os.open(LOCKFILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)

def _active(c):
    v = Storage.get(c, 'channel_profile_active', '')
    return int(v) if v.isdigit() else None

def _dirsync():
    run_file._dir_sync(os.path.dirname(os.path.abspath(JOURNAL)))

def _save_journal(old, new, old_id, new_id):
    # A private, transient full-file rollback is necessary because run.py is
    # bind-mounted by inode. It is never part of a profile and is removed after commit.
    payload = {
        'old': run_file.encode_journal_bytes(old),
        'new': run_file.encode_journal_bytes(new),
        'old_id': old_id,
        'new_id': new_id,
    }
    run_file.save_journal(JOURNAL, payload)
    _dirsync()

def _clear_journal():
    run_file.clear_journal(JOURNAL)
    _dirsync()

def _recover():
    try:
        payload=run_file.load_journal(JOURNAL)
        if payload is None: return
        old=run_file.decode_journal_bytes(payload['old'])
        new=run_file.decode_journal_bytes(payload['new'])
        with miner.read_db() as (c,_):
            active=_active(c)
        target=old if active==payload['old_id'] else new if active==payload['new_id'] else None
        if target is None: raise ValueError('unknown active profile')
        with open(miner.CONFIG,'r+b') as f:
            fcntl.flock(f,fcntl.LOCK_EX); current=f.read()
            if current not in (old,new):
                raise ValueError('configuration changed or incomplete; manual recovery required')
            if current!=target: miner.write_inplace(f, current, target)
        _clear_journal()
    except Exception as e:
        if isinstance(e, miner.Problem) and e.msg == cfg.ERR_FILE_ROLLBACK_FAILED:
            raise
        raise miner.Problem(503, cfg.PROFILE_RECOVERY_REQUIRED.format(error=type(e).__name__)) from e

def recover():
    with miner.LOCK:
        _recover()

def _config_file():
    return open(miner.CONFIG,'r+b')

def _reconcile(c, data):
    _,_,entries=miner.parse_config(data)
    miner.apply_miner_config_state(c, Storage, [x['login'] for x in entries])

def _init(c,data):
    if _active(c) is None:
        _reconcile(c,data)
        data=json.dumps(model.capture(c,data),ensure_ascii=False,separators=(',',':'))
        cur=c.execute("INSERT INTO channel_profiles(name,name_key,snapshot) VALUES(?,?,?)",('Основной','основной',data))
        Storage.put(c,'channel_profile_active',cur.lastrowid)
        Storage.put(c,'channel_profile_date_migration_open','1')
    active=_active(c)
    if not c.execute('SELECT 1 FROM channel_profiles WHERE id=?',(active,)).fetchone():
        raise miner.Problem(503, cfg.ACTIVE_PROFILE_NOT_FOUND)
    return active

def active_id():
    if not os.path.isfile(miner.DB): return None
    with Storage.open_read(miner.DB) as c:
        try:
            row=c.execute("SELECT value FROM settings WHERE key='channel_profile_active'").fetchone()
        except sqlite3.OperationalError:
            return None
        return int(row[0]) if row and str(row[0]).isdigit() else None

def dates_migration_open():
    if not os.path.isfile(miner.DB): return True
    with Storage.open_read(miner.DB) as c:
        try:
            rows=dict(c.execute("SELECT key,value FROM settings WHERE key IN ('channel_profile_active','channel_profile_date_migration_open')"))
        except sqlite3.OperationalError:
            return True
        return not rows.get('channel_profile_active') or rows.get('channel_profile_date_migration_open')=='1'

def name_value(name):
    limit = cfg.PROFILE_NAME_MAX_LENGTH
    if not isinstance(name,str) or not name.strip() or len(name.strip())>limit or any(ord(ch)<32 for ch in name):
        raise miner.Problem(400, cfg.PROFILE_NAME_INVALID.format(max=limit))
    name=name.strip(); return name,name.casefold()

def _open():
    try: return _config_file()
    except OSError as e: raise miner.Problem(503, cfg.PROFILE_OPEN_MINER_FAILED) from e

def list_profiles():
    recover()
    with miner.LOCK:
        with _open() as f:
            fcntl.flock(f,fcntl.LOCK_SH); data=f.read()
            with miner.write_db() as (c,_):
                active=_init(c,data)
                return {'active':active,'profiles':[{'id':r['id'],'name':r['name']} for r in c.execute('SELECT id,name FROM channel_profiles ORDER BY id')]}

def create(name):
    name,key=name_value(name); list_profiles()
    with miner.write_db() as (c,_):
        if c.execute('SELECT 1 FROM channel_profiles WHERE name_key=?',(key,)).fetchone():
            raise miner.Problem(409, cfg.PROFILE_NAME_TAKEN)
        cur=c.execute('INSERT INTO channel_profiles(name,name_key,snapshot) VALUES(?,?,?)',(name,key,json.dumps(model.empty_snapshot(),ensure_ascii=False)))
        return {'id':cur.lastrowid,'name':name}

def rename(pid,name):
    name,key=name_value(name); list_profiles()
    with miner.write_db() as (c,_):
        if c.execute('SELECT 1 FROM channel_profiles WHERE name_key=? AND id<>?',(key,pid)).fetchone(): raise miner.Problem(409, cfg.PROFILE_NAME_TAKEN)
        if not c.execute('UPDATE channel_profiles SET name=?,name_key=? WHERE id=?',(name,key,pid)).rowcount: raise miner.Problem(404, cfg.PROFILE_NOT_FOUND_ERROR)
    return {'ok':True}

def delete(pid):
    list_profiles()
    with miner.write_db() as (c,_):
        if pid==_active(c): raise miner.Problem(409, cfg.ACTIVE_PROFILE_DELETE_FORBIDDEN)
        if not c.execute('DELETE FROM channel_profiles WHERE id=?',(pid,)).rowcount: raise miner.Problem(404, cfg.PROFILE_NOT_FOUND_ERROR)
    return {'ok':True}

def _login(value):
    # miner.login_value signals a 400 Problem; a snapshot must fail as corrupt instead.
    try: return miner.login_value(value)
    except miner.Problem as e: raise ValueError('invalid login') from e

def _validate_snapshot(snap):
    """Normalize a profile snapshot or raise ValueError before any mutation."""
    return model.validate_snapshot(snap, login=_login)

def _restore(c, snap):
    # The caller validates the snapshot before any mutation.
    c.execute('DELETE FROM watchlist_names')
    for item in snap['lists']:
        login=item['login']; kind=item['list']
        c.execute('INSERT INTO watchlist_names(login,list) VALUES(?,?)',(login,kind))
        if kind == 'black':
            Storage.purge_channel(c, login)
    c.execute('DELETE FROM watchlist_white_order')
    for item in snap['lists']:
        if item['list']=='white' and item['added_at'] is not None:
            c.execute('INSERT INTO watchlist_white_order(login,added_at,seq) VALUES(?,?,?)',(item['login'],item['added_at'],item['seq']))
    c.execute('UPDATE watchlist_white_sequence SET value=MAX(value,COALESCE((SELECT MAX(seq) FROM watchlist_white_order),0)) WHERE id=1')
    c.execute('DELETE FROM miner_config_state')
    for login in snap['miner_logins']:
        c.execute('INSERT INTO miner_config_state(login) VALUES(?)',(login,))
    c.execute('DELETE FROM outbox'); c.execute('DELETE FROM watches')
    for k in model.MODES: c.execute('DELETE FROM settings WHERE substr(key,1,?)=?', (len(k)+1,k+':'))
    c.execute('UPDATE channels SET alerts=1')
    for entry in snap['channels']:
        channel_id=entry['id']; login=entry['login']
        row=c.execute('SELECT login FROM channels WHERE id=?',(channel_id,)).fetchone()
        if row is None: c.execute('INSERT INTO channels(id,login,alerts) VALUES(?,?,?)',(channel_id,login,int(entry['alerts'])))
        else: c.execute('UPDATE channels SET alerts=? WHERE id=?',(int(entry['alerts']),channel_id))
        for k in model.MODES:
            value=entry['modes'][k]
            if value!='inherit': Storage.put(c,k+':'+channel_id,value)
        for rid in entry['watches']:
            c.execute('INSERT INTO watches(channel_id,reward_id,fired,watch_token) VALUES(?,?,0,lower(hex(randomblob(16))))',(channel_id,rid))
            Storage.init_watch_state(c,channel_id,rid)
    # Re-evaluate against live data; log-derived data was never copied into profiles.
    for entry in snap['channels']: Storage.evaluate(c,entry['id'])

def switch(pid):
    recover()
    with miner.LOCK:
        with _open() as f:
            try:
                fcntl.flock(f,fcntl.LOCK_EX); old=f.read()
            except OSError as e:
                raise miner.Problem(503, cfg.ERR_MINER_ACCESS) from e
            journal_saved = False
            written = False
            try:
                with miner.write_db() as (c,_):
                    active=_init(c,old)
                    if active==pid: return {'ok':True,'active':pid,'restart_required':False}
                    row=c.execute('SELECT snapshot FROM channel_profiles WHERE id=?',(pid,)).fetchone()
                    if not row: raise miner.Problem(404, cfg.PROFILE_NOT_FOUND_ERROR)
                    try:
                        snap=json.loads(row['snapshot'])
                        # Validate before any mutation: a corrupt profile must not
                        # leave a half-restored state.
                        snap=_validate_snapshot(snap)
                        new=model.replace_miner_list(old,snap['miner_list_b64'],snap['miner_logins'])
                    except (ValueError,KeyError,TypeError) as e:
                        raise miner.Problem(409, cfg.PROFILE_CORRUPTED) from e
                    try:
                        _reconcile(c,old)
                        current=model.capture(c,old)
                        c.execute('UPDATE channel_profiles SET snapshot=? WHERE id=?',(json.dumps(current,ensure_ascii=False,separators=(',',':')),active))
                        _restore(c,snap)
                        Storage.put(c,'channel_profile_active',pid)
                        Storage.put(c,'channel_profile_date_migration_open','0')
                    except sqlite3.IntegrityError as e:
                        raise miner.Problem(409, cfg.PROFILE_CORRUPTED) from e
                    f.seek(0)
                    if f.read()!=old: raise miner.Problem(409, cfg.PROFILE_CONFIG_CHANGED_RETRY)
                    _save_journal(old,new,active,pid)
                    journal_saved = True
                    try:
                        miner.write_inplace(f, old, new)
                    except BaseException as e:
                        # write_inplace verified restoration of old bytes unless
                        # rollback itself failed; keep the journal for recover().
                        if not (isinstance(e, miner.Problem)
                                and e.msg == cfg.ERR_FILE_ROLLBACK_FAILED):
                            _clear_journal()
                            journal_saved = False
                        raise
                    written = True
            except BaseException as original:
                if written:
                    miner.restore_inplace(f, old, original)
                    written = False
                    if journal_saved:
                        _clear_journal()
                        journal_saved = False
                raise
            # Both the new bytes and the DB commit are verified here.
            if journal_saved:
                _clear_journal()
    return {'ok':True,'active':pid,'restart_required':True}
