"""Deploy the already-tested bridge with retained device/backend backups."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent
SPEAKER = 'oh2p'
BACKEND = 'user@backend-host'


def remote(host, command, data=None, timeout=90):
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host, command],
                            input=data, capture_output=True, timeout=timeout)
    output = result.stdout.decode('utf-8', errors='replace').strip()
    if output:
        print(output, flush=True)
    if result.returncode:
        raise RuntimeError(f'{host}: {command}\n{result.stderr.decode("utf-8", errors="replace")}')


def upload(host, local, destination):
    remote(host, 'cat > ' + destination, (ROOT / local).read_bytes())


print('Backing up existing deployments', flush=True)
remote(SPEAKER, '''mkdir -p /data/bridge-backup-20261114
test -e /data/bridge-backup-20261114/speech-bridge || cp -p /data/speech-bridge /data/bridge-backup-20261114/speech-bridge
test -e /data/bridge-backup-20261114/init.sh || cp -p /data/init.sh /data/bridge-backup-20261114/init.sh''')
remote(BACKEND, '''mkdir -p ~/voice-harness/backup-before-fix-20261114
test -e ~/voice-harness/backup-before-fix-20261114/voice_sidecar.py || cp -p ~/voice-harness/voice_sidecar.py ~/voice-harness/backup-before-fix-20261114/voice_sidecar.py''')
print('Uploading new files', flush=True)
upload(SPEAKER, 'speech-bridge.v2', '/data/speech-bridge.v2')
upload(SPEAKER, 'bridge-service.sh', '/data/bridge-service.sh')
upload(SPEAKER, 'device-init.sh', '/data/init.sh.v2')
upload(BACKEND, 'voice_sidecar.py', '~/voice-harness/voice_sidecar.py.new')
remote(BACKEND, 'python3 -m py_compile ~/voice-harness/voice_sidecar.py.new')
remote(SPEAKER, 'sh -n /data/bridge-service.sh && chmod 755 /data/bridge-service.sh /data/speech-bridge.v2 /data/init.sh.v2')
print('Switching services', flush=True)
remote(BACKEND, 'systemctl --user stop voice-sidecar')
try:
    remote(SPEAKER, 'mv /data/speech-bridge.v2 /data/speech-bridge && sh /data/bridge-service.sh start')
    remote(SPEAKER, 'sh /data/bridge-service.sh status && mv /data/init.sh.v2 /data/init.sh')
    remote(BACKEND, 'mv ~/voice-harness/voice_sidecar.py.new ~/voice-harness/voice_sidecar.py && systemctl --user start voice-sidecar')
except Exception:
    # The device launcher restores native voice after a startup failure.
    # Do not reconnect the old sidecar to an incompatible or failed takeover.
    print('Deployment did not finish; backend remains stopped pending inspection.', flush=True)
    raise
print('Deployment complete; verify registration and the backend handshake.', flush=True)
