"""Служба на хосте: только чтение файла в miner через docker exec."""
import json, re, sqlite3, subprocess, sys, time, traceback
from app import config as cfg
from app import runtime
from app.domain.parser import parse, apply
from app.infrastructure import docker as docker_runner
from app.infrastructure.miner_scripts import (
    ARCHIVE_NAME, DELETE_PROTOCOL, LOG_PATH, delete_archives_script,
    remote_scan_script, valid_archive_entry,
)
from app.infrastructure.storage import Storage
from app.services import archives as archive_service

DB=runtime.bot_db()
MINER=runtime.miner_container()
LOG_RETENTION_DAYS=runtime.log_retention_days()
# Читаем целые строки, без записи лога на диск хоста. Смена inode/усечение сбрасывают offset.
REMOTE = remote_scan_script()
DELETE_SCRIPT = delete_archives_script()

_LOGIN = r'[A-Za-z0-9_]{1,%d}' % cfg.LOGIN_MAX_LENGTH
_SET_STATE = re.compile(
    r'\[set_(online|offline)\]:.*?Streamer\(username=(' + _LOGIN +
    r'),[^\n]*?\) is (Online|Offline)!'
)


def stream_event(line):
    # Passive extraction from an existing successful miner query, never a Twitch request.
    if 'VideoPlayerStreamInfoOverlayChannel' not in line or 'Data: ' not in line or ', Status code: 200, Content: ' not in line:
        return None
    import ast
    try:
        request=ast.literal_eval(line.split('Data: ',1)[1].split(', Status code:',1)[0])
        if request.get('operationName')!='VideoPlayerStreamInfoOverlayChannel': return None
        login=request['variables']['channel']
        response=json.loads(line.split(', Status code: 200, Content: ',1)[1])
        if response.get('errors') or not isinstance(login,str) or not re.fullmatch(_LOGIN,login): return None
        user=response['data']['user']
        if not isinstance(user,dict) or str(user.get('login','')).lower()!=login.lower() or 'stream' not in user: return None
        stream=user['stream']
        if stream is not None and not isinstance(stream,dict): return None
        return (login.lower(),'offline' if stream is None else 'online',line[:17])
    except (ValueError,TypeError,KeyError,AttributeError,SyntaxError,RecursionError):
        return None


def _docker_run(args, input_bytes=None,
                timeout=cfg.COLLECTOR_DOCKER_TIMEOUT_SECONDS):
    # Docker-доступ ограничивается правами на docker.sock на хосте.
    result = docker_runner.run(
        args,
        input_bytes=input_bytes,
        timeout=timeout,
        check=True,
    )
    return result.stdout


def scan(db):
    with db.read() as c:
        ident=db.get(c,'source_id'); offset=db.get(c,'source_offset','0')
    try:
        batch=json.loads(_docker_run(['exec',MINER,'python','-c',REMOTE,ident,offset]))
        session=batch.get('session')
        import base64
        events=[]; online=[]; bad=0
        for item in batch['lines']:
            line=base64.b64decode(item,validate=True).decode('utf-8','replace')
            event=parse(line)
            # Новый сеанс майнера делает предыдущие статусы недействительными.
            if '[run]:' in line and 'Start session:' in line:
                online.append((None,'session',None))
            # События берём только из строки, не из JSON ответов Twitch.
            found=_SET_STATE.search(line)
            if found and found.group(1).lower()==found.group(3).lower():
                stamp=line[:17] if re.match(r'^\d{2}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}',line) else None
                online.append((found.group(2).lower(),found.group(1).lower(),stamp))
            stream=stream_event(line)
            if stream: online.append(stream)
            if event: events.append(event)
            elif ('ChannelPointsContext' in line and 'Content: ' in line) or ('Received: ' in line and 'community-points-user-v1.' in line and ('points-earned' in line or 'points-spent' in line)): bad+=1
        with db.tx() as c:
            # При смене процесса или ротации старые состояния более не подтверждены.
            previous_session=db.get(c,'online_session')
            same_file=db.get(c,'source_id')==batch['id'] and not batch.get('reset',False)
            reset=not session or not same_file or previous_session!=session
            # На первом подключении нельзя отличить старый маркер от текущего.
            trust_marker=bool(previous_session) and same_file and db.get(c,'caught_up')=='1'
            if reset:
                c.execute('DELETE FROM channel_online')
                db.put(c,'online_primed','0')
            # В backlog пригодны только события после маркера последнего сеанса.
            primed=not reset and db.get(c,'online_primed')=='1'
            for login,state,stamp in online:
                if state=='session':
                    if trust_marker: c.execute('DELETE FROM channel_online'); primed=True
                    continue
                if primed and session:
                    c.execute('INSERT INTO channel_online(login,state,observed_at,collected_at) VALUES(?,?,?,?) ON CONFLICT(login) DO UPDATE SET state=excluded.state,observed_at=excluded.observed_at,collected_at=excluded.collected_at',(login,state,stamp,time.time()))
            if session and (batch['eof'] or primed): db.put(c,'online_primed','1')
            db.put(c,'online_session',session or ''); db.put(c,'online_source_ok',int(bool(session)))
            for event in events:
                apply(c,event)
            # Publish the current source state before evaluating online eligibility.
            db.put(c,'caught_up',int(batch['eof']))
            db.put(c,'source_status','ok'); db.put(c,'heartbeat',time.time())
            # Evaluate once the backlog is caught up, or when a continuous backlog
            # persists too long: otherwise a fast-growing log starves evaluation.
            now=time.time(); backlogged=False
            if batch['eof']:
                db.put(c,'backlog_since','')
            else:
                since=db.get(c,'backlog_since','')
                if not since:
                    since=str(now); db.put(c,'backlog_since',since)
                try: backlogged=now-float(since)>=cfg.BACKLOG_EVAL_SECONDS
                except ValueError:
                    # Испорченное значение не должно блокировать оценку навсегда.
                    since=str(now); db.put(c,'backlog_since',since); backlogged=False
            # Availability/price notifications progress even while catching up.
            db.process_reward_events(c)
            if batch['eof'] or backlogged:
                for row in c.execute('SELECT DISTINCT channel_id FROM watches').fetchall(): db.evaluate(c,row[0])
            db.put(c,'source_id',batch['id']); db.put(c,'source_offset',batch['offset']); db.put(c,'caught_up',int(batch['eof'])); db.put(c,'total_events',int(db.get(c,'total_events','0'))+len(events))
            db.put(c,'archive_present',int(batch['archive'])); db.put(c,'archive_entries',json.dumps(batch.get('archive_entries',[]))); db.put(c,'source_status','ok'); db.put(c,'heartbeat',time.time()); db.put(c,'last_check',time.strftime('%Y-%m-%d %H:%M:%S'))
            if events:
                newest=max((e[-1] for e in events if e[-1]), default='')
                if newest and newest>db.get(c,'last_data',''): db.put(c,'last_data',newest)
            if bad: db.put(c,'parse_errors',int(db.get(c,'parse_errors','0'))+bad)
            db.put(c,'last_scan_count',len(events)); db.put(c,'scan_seq',int(db.get(c,'scan_seq','0'))+1)
        return batch['eof']
    except (subprocess.SubprocessError,OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:
        with db.tx() as c:
            db.put(c,'online_source_ok','0'); db.put(c,'source_status',cfg.SOURCE_READ_ERROR); db.put(c,'heartbeat',time.time())
            db.put(c,'last_check',time.strftime('%Y-%m-%d %H:%M:%S'))
            db.put(c,'scan_seq',int(db.get(c,'scan_seq','0'))+1)
        return True


def delete_archive(db):
    # Удаляем только файлы из подтверждённого списка.
    with db.read() as c:
        payload=db.get(c,'archive_delete_payload','[]')
        requested_by=db.get(c,'delete_result','')
        token=db.get(c,'delete_request_token','')

    try:
        items=json.loads(payload)
        if not isinstance(items,list) or not items:
            raise ValueError('empty')

        outcome=json.loads(_docker_run(
            ['exec','-i',MINER,'python','-c',DELETE_SCRIPT],
            input_bytes=payload.encode('utf-8'),
        ))
        auto=str(requested_by).startswith(cfg.AUTO_CLEAN_PREFIX)
        message=cfg.archives_deleted(outcome['deleted'], outcome['skipped'], auto)
    except (
        subprocess.SubprocessError,OSError,ValueError,TypeError,KeyError
    ):
        message=cfg.archives_delete_failed(str(requested_by).startswith(cfg.AUTO_CLEAN_PREFIX))

    # Пока шёл docker exec, запрос мог быть заменён новым: фиксируем результат
    # только для того запроса, который реально выполняли.
    with db.tx() as c:
        archive_service.finish_deletion(c, db, payload, token, message)


def maybe_queue_auto_delete(db):
    # Удаляем только старые датированные архивы; активный .log не трогаем.
    # Общие проверки и запись — в сервисе архивов, одной транзакцией.
    return archive_service.maybe_queue_auto_delete(db, LOG_RETENTION_DAYS)


def main():
    db=Storage(DB); last=0; last_request=''
    while True:
        try:
            with db.read() as c:
                interval=max(1,int(db.get(c,'interval',str(cfg.DEFAULT_INTERVAL_SECONDS)))); req=db.get(c,'refresh_request'); delete=db.get(c,'delete_requested','0')
            if delete == '1': delete_archive(db)
            now=time.monotonic()
            if now-last>=interval or req!=last_request:
                last_request=req; caught_up=scan(db); last=time.monotonic()
                if not caught_up: last=0
                else: maybe_queue_auto_delete(db)
            time.sleep(.5)
        except Exception as exc:
            print(cfg.COLLECTOR_ERROR_LOG, type(exc).__name__, file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            time.sleep(5)
if __name__=='__main__': main()
