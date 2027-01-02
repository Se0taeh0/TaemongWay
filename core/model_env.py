"""Resolve the authentication directory before attributing usage to a slot."""
def codex_env(data, home, path, slot, default):
    env = {'HOME': str(home), 'PATH': path, 'LANG': 'C.UTF-8', 'TZ': 'Asia/Seoul'}
    if slot not in ('A', 'B'):
        if slot == default:
            return env
        raise PermissionError('unknown Codex slot')
    directory = data / 'login' / slot / 'codex'
    if not directory.exists() and not directory.is_symlink() and slot == default:
        return env  # legacy single-account installation
    if (directory.resolve() != directory or not directory.is_dir()
            or directory.stat().st_mode & 0o077):
        raise PermissionError('private Codex slot required')
    env['CODEX_HOME'] = str(directory)
    return env
