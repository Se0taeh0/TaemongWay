"""Owner media actions. Only the current, direct owner message can authorize capture."""
import re

CAPTURE = {
    'camera_photo': r'(?:웹캠|카메라)(?:으로|로)?\s*(?:사진|캡처)',
    'camera_video': r'(?:웹캠|카메라)(?:으로|로)?\s*(?:동영상|영상|녹화)',
    'screen_photo': r'(?:화면\s*(?:캡처|캡쳐|사진)|스크린샷)',
    'screen_video': r'화면\s*(?:녹화|영상)',
}
LABELS = dict(zip(CAPTURE, ('카메라 사진 촬영','카메라 영상 촬영','화면 캡처','화면 녹화')))
LABELS['make_video']='이미지로 영상 제작'


def direct_capture(text, op, seconds):
    duration = rf'(?:{seconds}\s*초(?:간)?\s*)?' if seconds == 5 else rf'{seconds}\s*초(?:간)?\s*'
    if op.endswith('photo'):
        duration = ''
    return bool(re.fullmatch(
        r'(?:내\s*)?(?:(?:pc|컴퓨터|데스크탑)\s*)?' + CAPTURE[op] + r'\s*' + duration +
        r'(?:(?:찍어|해|촬영해|녹화해|떠)\s*(?:줘|서)?\s*)?(?:(?:보여|보내)\s*줘)?[.!]?', text.strip(), re.I))


def create(r, tg, room, obj, meta):
    import pc_media
    op = obj['relay_tool']
    seconds = int(obj.get('query') or '5')
    if not 1 <= seconds <= 60:
        raise ValueError('duration must be 1..60')
    root = r.workspace(room)
    if op == 'make_video':
        images = (obj.get('content') or '').splitlines()
        if not images:
            raise ValueError('image filenames required')
        path = pc_media.create(op, None, root, seconds, images=images)
    else:
        name = obj['name']
        host = (r.CONF.get('ssh_hosts') or {}).get(name)
        if not host or r.CONF.get('allow_external') is not True:
            meta['status']='denied'
            return 'PC 연결 설정을 확인해 줘.'
        direct = getattr(r.meter,'capture_request','')
        r.meter.capture_request=''
        if not (name=='pc' and direct_capture(direct,op,seconds)):
            if not r._confirm_full(tg,room,meta,f'{name} · {LABELS[op]} ' + (f'{seconds}초' if op.endswith('video') else '1장')):
                meta['status']='denied'
                return '촬영 취소'
        path = pc_media.create(op,host,root,seconds)
    return f'저장 완료 · {path.name} ({path.stat().st_size} bytes). 전송 요청 시에만 [파일](sandbox:{path.name}) 사용.'
