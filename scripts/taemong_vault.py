#!/usr/bin/env python3
"""Taemong-gateway 비밀번호 금고 CLI (GNOME Keyring + 암호화 백업, 평문 출력 금지)."""
import argparse
import getpass
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(BASE / 'core'), str(BASE)]
import vault_store  # noqa: E402


def main():
    ap = argparse.ArgumentParser(prog='taemong-vault', description='Taemong-gateway 비밀번호 금고 관리')
    ap.add_argument('--data', default=str(BASE / os.environ.get('RELAY_DATA', 'data')))
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_add = sub.add_parser('add', help='사이트 로그인 추가/수정 (비밀번호는 화면에 표시되지 않음)')
    p_add.add_argument('handle', help='사이트 별칭 (소문자·숫자·-·_, 예: github, huggingface)')
    p_add.add_argument('--origin', required=True, help='로그인 페이지 origin (예: https://github.com)')
    p_add.add_argument('--extra-origin', action='append', default=[], help='추가 허용 origin (반복 가능)')
    p_add.add_argument('--user', required=True, help='로그인 아이디 또는 이메일')
    p_add.add_argument('--otp', action='store_true', help='2차 인증(TOTP) 시드도 함께 입력')
    p_add.add_argument('--note', default='', help='메모 (선택)')

    p_org = sub.add_parser('add-origin', help='기존 항목에 추가 허용 origin 연결')
    p_org.add_argument('handle', help='기존 별칭')
    p_org.add_argument('origin', help='추가할 HTTPS origin')

    sub.add_parser('list', help='등록된 항목 목록 (비밀번호 미표시)')

    p_rm = sub.add_parser('rm', help='등록된 항목 삭제')
    p_rm.add_argument('handle', help='삭제할 별칭')

    p_chk = sub.add_parser('check', help='비밀번호가 정상 저장됐는지 확인 (값 미표시)')
    p_chk.add_argument('handle', help='확인할 별칭')

    p_imp = sub.add_parser('import-hermes', help='헤르메스 금고(~/.hermes/vault) 로그인 항목 안전 이식')
    p_imp.add_argument('--hermes-dir', default='', help='헤르메스 vault 폴더 경로 (기본 ~/.hermes/vault)')

    args = ap.parse_args()
    data_dir = Path(args.data)

    if args.cmd == 'add':
        pw = getpass.getpass(f'[{args.handle}] 비밀번호 입력 (표시 안 됨): ')
        if not pw:
            print('취소: 비밀번호가 비어 있습니다.', file=sys.stderr)
            raise SystemExit(1)
        otp = getpass.getpass(f'[{args.handle}] OTP 시드/URI 입력 (선택, 표시 안 됨): ') if args.otp else ''
        info = vault_store.add_item(
            data_dir, args.handle, args.origin, args.user, pw,
            note=args.note, extra_origins=args.extra_origin, otp_secret=otp,
        )
        print(f"저장 완료: {info['handle']} ({', '.join(info['origins'])} / {info['username']})")
    elif args.cmd == 'add-origin':
        origins = vault_store.add_origin(data_dir, args.handle, args.origin)
        print(f"허용 주소 갱신: {args.handle} -> {', '.join(origins)}")
    elif args.cmd == 'list':
        items = vault_store.list_items(data_dir)
        if not items:
            print('등록된 금고 항목이 없습니다.')
            return
        for it in items:
            note = f"  [{it['note']}]" if it['note'] else ''
            otp = ' [OTP]' if it.get('has_otp') else ''
            orgs = ', '.join(it.get('origins') or [it['origin']])
            print(f"- {it['handle']}: {orgs} ({it['username']}){otp}{note}")
    elif args.cmd == 'rm':
        existed = vault_store.remove_item(data_dir, args.handle)
        print('삭제 완료' if existed else '해당 별칭이 없어 금고 잔여 항목만 정리했습니다.')
    elif args.cmd == 'check':
        try:
            item = vault_store.resolve_secret(data_dir, args.handle)
            otp_note = ' / OTP 있음' if item.get('otp_secret') else ''
            print(f"정상: {args.handle} ({', '.join(item['origins'])} / {item['username']} / 비밀번호 길이 {len(item['password'])}{otp_note})")
        except Exception as exc:
            print(f'확인 실패: {exc}', file=sys.stderr)
            raise SystemExit(1)
    elif args.cmd == 'import-hermes':
        res = vault_store.import_hermes_vault(data_dir, args.hermes_dir or None)
        print(f"이식 완료: {len(res['imported'])}건 (건너뜀 {len(res['skipped'])}건)")
        for it in res['imported']:
            note = f" [{it['handle']}]" if it else ''
            print(f"  + {it['handle']}: {it['origin']} ({it['username']})")
        for sk in res['skipped']:
            print(f"  - 건너뜀: {sk['label']} ({sk['reason']})")


if __name__ == '__main__':
    main()
