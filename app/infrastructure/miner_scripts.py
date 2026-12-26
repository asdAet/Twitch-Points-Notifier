"""Python snippets executed inside the miner container.

The collector and the API must resolve the active log path the same way; one
shared snippet prevents the read, log and delete scripts from drifting apart.
Archive naming and confirmation rules live in the pure ``app.domain.archives``
module and are re-exported here so existing imports keep their identity.
"""

from app.domain.archives import (
    ARCHIVE_NAME,
    DELETE_PROTOCOL,
    archive_date,
    is_archive_name,
    valid_archive_entry,
)

# Requires ``os`` and ``re`` to be imported by the surrounding script.
LOG_PATH = r'''logdir='/usr/src/app/logs'
path=os.environ.get('MINER_LOG_PATH','')
if not path:
 try:
  candidates=[e.name for e in os.scandir(logdir)
   if e.is_file(follow_symlinks=False) and e.name.endswith('.log') and not re.search(r'\.log\.\d{4}-\d{2}-\d{2}$',e.name)]
  for name in ('miner.log','debug.log'):
   if name in candidates: path=os.path.join(logdir,name); break
  if not path and candidates: path=os.path.join(logdir,sorted(candidates)[0])
 except OSError:
  pass
if not path: path=os.path.join(logdir,'miner.log')
'''


def remote_scan_script():
    """Script that reads new complete log lines and lists dated archives."""
    return (
        r'''import sys,json,os,base64,re,stat,datetime
''' + LOG_PATH + r'''old=sys.argv[1]; offset=int(sys.argv[2]); limit=4*1024*1024; maxline=16*1024*1024; chunk_size=1024*1024
with open(path,'rb') as f:
 st=os.fstat(f.fileno()); ident=str(st.st_dev)+':'+str(st.st_ino)
 reset=(old!=ident or offset>st.st_size)
 if reset: offset=0
 f.seek(offset); lines=[]; total=0; incomplete=False
 while total<limit:
  start=f.tell(); line=f.readline(maxline+1)
  if len(line)>maxline:
   # Слишком длинную строку отбрасываем до следующего \n кусками постоянного размера.
   while True:
    chunk=f.read(chunk_size)
    if not chunk: break
    cut=chunk.find(b'\n')
    if cut>=0:
     f.seek(f.tell()-(len(chunk)-cut-1))
     break
   continue
  if not line: break
  if not line.endswith(b'\n'): f.seek(start); incomplete=True; break
  lines.append(base64.b64encode(line).decode('ascii'));total+=len(line)
 archives=[]
 try:
  for entry in os.scandir(os.path.dirname(path)):
   if not re.fullmatch(r'@ARCHIVE_NAME@',entry.name): continue
   try:
    datetime.date.fromisoformat(entry.name[-10:])
    info=entry.stat(follow_symlinks=False)
    if stat.S_ISREG(info.st_mode):
     archives.append({
      'name':entry.name,
      'dev':info.st_dev,
      'ino':info.st_ino,
      'mtime':info.st_mtime_ns,
      'size':info.st_size
     })
   except (OSError,ValueError): continue
 except OSError:
  archives=[]
 archives.sort(key=lambda x:x['name'])
 print(json.dumps({
  'reset':reset,
  'session':open('/proc/sys/kernel/random/boot_id').read().strip()+':'+open('/proc/1/stat').read().rsplit(')',1)[1].split()[19],
  'id':ident,
  'offset':f.tell(),
  'eof':incomplete or f.tell()>=st.st_size,
  'lines':lines,
  'archive':bool(archives),
  'archive_entries':archives
 }))'''
    ).replace('@ARCHIVE_NAME@', ARCHIVE_NAME)


def delete_archives_script():
    """Script that deletes confirmed archives only when identity still matches."""
    return (
        r'''import sys,json,os,re,stat,datetime
''' + LOG_PATH + r'''root=os.path.dirname(path) or logdir
items=json.load(sys.stdin)
deleted=0
skipped=0

for item in items:
 try:
  name=item['name']
  if not isinstance(name,str) or not re.fullmatch(
   r'@ARCHIVE_NAME@',name
  ):
   skipped+=1
   continue

  datetime.date.fromisoformat(name[-10:])
  path=os.path.join(root,name)
  s=os.stat(path,follow_symlinks=False)

  if not stat.S_ISREG(s.st_mode) or (
   s.st_dev,s.st_ino,s.st_mtime_ns,s.st_size
  ) != (
   item['dev'],item['ino'],item['mtime'],item['size']
  ):
   skipped+=1
   continue

  os.unlink(path)
  deleted+=1

 except (OSError,ValueError,KeyError,TypeError):
  skipped+=1

print(json.dumps({'deleted':deleted,'skipped':skipped}))
'''
    ).replace('@ARCHIVE_NAME@', ARCHIVE_NAME)


def file_log_script():
    """Read only a bounded suffix of the miner's active DEBUG log."""
    return (
        r'''import os,sys,json,re
''' + LOG_PATH + r'''count=int(sys.argv[1]); limit=1024*1024
try:
 with open(path,'rb') as f:
  f.seek(0,2); size=f.tell(); start=max(0,size-limit); f.seek(start); data=f.read(limit)
except FileNotFoundError:
 print(json.dumps({'logs':'','truncated':False},ensure_ascii=False)); raise SystemExit(0)
if start:
 pos=data.find(b'\n'); data=data[pos+1:] if pos>=0 else b''
lines=data.decode('utf-8','replace').splitlines()
print(json.dumps({'logs':'\n'.join(lines[-count:]),'truncated':start>0 and len(lines)<count},ensure_ascii=False))
'''
    )


__all__ = [
    'ARCHIVE_NAME', 'DELETE_PROTOCOL', 'LOG_PATH', 'archive_date',
    'delete_archives_script', 'file_log_script', 'is_archive_name',
    'remote_scan_script', 'valid_archive_entry',
]
