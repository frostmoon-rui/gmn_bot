"""Offline working-tree privacy guard. Report locations and rule names, never values."""
import hashlib
from pathlib import Path
import re
import subprocess
import sys

# Reviewed fixture lines only. Changing even a single byte requires another review.
FIXTURES = set(Path(__file__).with_name('privacy_fixtures.txt').read_text(encoding='ascii').split())

SECRET = re.compile(
    r"AIza[\w-]{35}|gh[pousr]_[a-zA-Z0-9]{30,}|github_pat_[\w]{40,}|"
    r"(?:sk-(?:proj-)?|qmk-)[a-zA-Z0-9_-]{24,}|AKIA[A-Z0-9]{16}|"
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|"
    r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{12,}|"
    r"(?i:\bBearer\s+[\w.~+/-]{20,}|"
    r"\b\w*(?:api_?key|access_?key|secret|password|token)['\"]?\s*[:=]\s*"
    r"['\"]?(?!\$\{|os\.|secrets\.|process\.|https?:)[\w.+/~-]{16,})"
)
ACCOUNT = re.compile(r"(?<![a-zA-Z0-9_])(?<!\d\.)[1-9][0-9]{6,10}(?![a-zA-Z0-9_])|"
                     r"(?i:\b(?:qq|uin|group_id|user_id|master_qq)\b\D{0,8}\d{5,11}\b)")
LAN = re.compile(r"(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))"
                 r"(?:\.\d{1,3}){2}(?![\d.])")
USER = re.compile(r"(?i)\bUser\s*=\s*['\"]?"+re.escape("frostmoon"+"rui")+r"\b")
PRIVATE_FILE = re.compile(r"(?i)(?:^|/)(?:\.env(?:\.local)?|\.ha_token|local_settings\.json|"
                          r"id_(?:rsa|ed25519)|[^/]+\.(?:sqlite3?|db|pem|p12|key))$")


def findings(path, text):
    if PRIVATE_FILE.search(path):
        yield 0, 'private file'
    for number, line in enumerate(text.splitlines(), 1):
        if USER.search(line):
            yield number, 'private service user'
        for pattern, rule in ((LAN, 'LAN address'), (ACCOUNT, 'account-sized number'),
                              (SECRET, 'possible credential')):
            if pattern.search(line):
                digest = hashlib.sha256((path + '\0' + line).encode()).hexdigest()[:24]
                if digest not in FIXTURES:
                    yield number, rule


def main():
    probes = ['gh' + 'p_' + 'A' * 36, 'api_key=' + 'b' * 30, 'User=' + 'frostmoon' + 'rui',
              '192.168.' + '5.8', 'qq=' + '2' * 9, 'group_id=' + '8' * 6]
    if not all(list(findings('sample', probe)) for probe in probes):
        raise RuntimeError('Privacy detector self-check failed')
    paths = subprocess.check_output(['git', 'ls-files', '-z']).decode().split('\0')[:-1]
    failed = False
    for path in paths:
        file = Path(path)
        if file.is_symlink() or not file.is_file():
            print('Unexpected file type in checkout')
            failed = True
            continue
        try:
            text = file.read_text(encoding='utf-8-sig')
        except UnicodeError:
            print('Unreviewed non-UTF-8 file')
            failed = True
            continue
        for line, rule in findings(path, text):
            print(f'{path}:{line}: {rule}')
            failed = True
    print(f'Scanned {len(paths)} tracked files.')
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
