"""Import a closed SQLite snapshot or reviewed text assets; never discover a profile."""
import argparse, os, json, sqlite3, re
from pathlib import Path
from contextlib import closing
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
import store


def migrate(src,root,room,owner):
    chat,topic=room.split(':')
    if not re.fullmatch(r'-?[0-9]+:[0-9]+',room) or not owner.isdecimal():
        raise ValueError('invalid identifiers')
    src=src.resolve(strict=True)
    if any(Path(str(src)+suffix).exists() for suffix in ('-wal','-journal')):
        raise ValueError('use a clean offline snapshot')
    with closing(sqlite3.connect(src.as_uri()+'?mode=ro&immutable=1',uri=True)) as old, closing(store.connect(root)) as db, db:
        old.execute('PRAGMA trusted_schema=OFF')
        rows=old.execute("""SELECT m.session_id,m.id,m.timestamp,m.role,m.content
          FROM messages m JOIN sessions s ON s.id=m.session_id
          WHERE s.source='telegram' AND CAST(s.chat_id AS TEXT)=?
          AND coalesce(nullif(CAST(s.thread_id AS TEXT),''),'0')=? AND CAST(s.user_id AS TEXT)=?
          AND m.role IN ('user','assistant') AND m.active=1 AND NOT coalesce(m.observed,0)
          ORDER BY m.timestamp,m.id""",(chat,topic,owner))
        return sum(store.insert(db,room+':owner-'+owner,role,body,ts,json.dumps([room,owner,sid,mid]))
                   for sid,mid,ts,role,body in rows)


def main():
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--apply',action='store_true',required=True)
    p.add_argument('--dest',type=Path,default=Path(__file__).resolve().parent.parent/'data')
    sub=p.add_subparsers(required=True,dest='kind')
    a=sub.add_parser('history'); a.add_argument('snapshot',type=Path); a.add_argument('--room',required=True); a.add_argument('--owner',required=True)
    a=sub.add_parser('asset'); a.add_argument('--room',required=True); a.add_argument('--owner',required=True); a.add_argument('source',type=Path); a.add_argument('relative',help='memories/{USER,MEMORY}.md or skills/NAME/SKILL.md')
    args=p.parse_args();root=args.dest.resolve()
    if not root.is_relative_to(Path(__file__).resolve().parent.parent) or root==Path(__file__).resolve().parent.parent:
        p.error('destination must be a private project subdirectory')
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.stat().st_mode & 0o077: p.error('private directory required')
    if args.kind=='history':
        print('imported:',migrate(args.snapshot,root,args.room,args.owner));return
    if not re.fullmatch(r'memories/(?:USER|MEMORY)\.md|skills/[a-zA-Z0-9_-]+/SKILL\.md',args.relative):
        p.error('invalid target')
    text=store.asset(args.source.parent,args.source.name)
    if not re.fullmatch(r'-?[0-9]+:[0-9]+',args.room) or not args.owner.isdecimal(): p.error('invalid scope')
    target=root/'assets'/(args.room+':owner-'+args.owner)/args.relative
    if not target.resolve().is_relative_to(root): p.error('unsafe target')
    target.parent.mkdir(parents=True,exist_ok=True)
    with target.open('x',encoding='utf8') as f: f.write(text)
    print('imported: 1')

if __name__=='__main__': main()
