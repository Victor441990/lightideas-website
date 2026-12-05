"""Print the fingerprint and size of a LaptopSeal installer for a release.

Usage:   python tools/release_fingerprint.py "C:\\path\\to\\LaptopSeal_Setup.exe"
         python tools/release_fingerprint.py "C:\\path\\to\\LaptopSeal_Setup.exe" --check-url <GitHub asset URL>
         python tools/release_fingerprint.py "C:\\path\\to\\LaptopSeal_Setup.exe" --check-live

It only READS the file you name (and, with --check-live, downloads the published copy to
compare). It changes nothing: you paste the printed lines into app.py yourself.

--check-url downloads the installer from the URL you give (use the GitHub release asset link) and
confirms it is byte-for-byte the file you fingerprinted. Run it AFTER publishing the GitHub release and
BEFORE pushing the website change, so a wrong or half-uploaded file is caught before any laptop sees it.

--check-live does the same through the website's own /laptopseal/download link. That link only serves the
new file once the website change is live, so use it AFTER pushing, as the final confirmation.
"""
import hashlib
import os
import sys
import urllib.request

LIVE_URL = 'https://lightideastechnology.com.ng/laptopseal/download'


def fingerprint(path):
    digest, size = hashlib.sha256(), 0
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def live_fingerprint(url=LIVE_URL):
    request = urllib.request.Request(url, headers={'User-Agent': 'LaptopSeal-ReleaseCheck'})
    digest, size = hashlib.sha256(), 0
    with urllib.request.urlopen(request, timeout=60) as response:
        for block in iter(lambda: response.read(1024 * 1024), b''):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def main(argv):
    rest = list(argv[1:])
    check_url = None
    if '--check-url' in rest:
        at = rest.index('--check-url')
        if at + 1 >= len(rest) or rest[at + 1].startswith('--'):
            print('--check-url needs the address of the published installer after it.')
            return 2
        check_url = rest[at + 1]
        del rest[at:at + 2]
    args = [a for a in rest if not a.startswith('--')]
    if len(args) != 1 or not os.path.isfile(args[0]):
        print('Give the path of the installer file, for example:')
        print('  python tools/release_fingerprint.py "C:\\path\\to\\LaptopSeal_Setup.exe"')
        return 2
    sha, size = fingerprint(args[0])
    print('File   :', args[0])
    print('Size   :', size, 'bytes')
    print('SHA-256:', sha)
    print()
    print('Paste these two lines into app.py (next to LAPTOPSEAL_SETUP_URL):')
    print("LAPTOPSEAL_SETUP_SHA256 = '%s'" % sha)
    print('LAPTOPSEAL_SETUP_SIZE = %d' % size)
    if check_url or '--check-live' in rest:
        where = check_url or LIVE_URL
        print()
        print('Downloading the published copy from %s to compare (this can take a few minutes)...' % where)
        live_sha, live_size = live_fingerprint(where)
        if (live_sha, live_size) == (sha, size):
            print('MATCH: the published installer is exactly this file. Safe to push the website change.')
        else:
            print('MISMATCH: the published installer is NOT this file (size %d, SHA-256 %s).' % (live_size, live_sha))
            print('Do not push the website change. Check the GitHub release and the URL in app.py.')
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
