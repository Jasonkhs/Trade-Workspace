"""在副本运行基线，保留命令、输出、用例列表与哈希。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET

base = Path(__file__).resolve().parent
version, suite, attempt = sys.argv[1:]
folder = {'v4':base/'okx_V4', 'v41':base/'okx_V4.1', 'v42':base.parent/'okx_V4.2'}[version]
out = base / 'checks' / f'{version}-{suite}-{attempt}'
out.mkdir(parents=True, exist_ok=False)
env = dict(os.environ, PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1', PYTHONHASHSEED='0')
if version == 'v42' and suite == 'main':
    tracked = [folder/'run.py', folder/'dashboard/offline.html']
    for name in ('runtime', 'tests', 'dashboard', 'execution', 'v41'):
        tracked.extend((folder/name).rglob('*.py'))
    snapshot = {p.relative_to(folder).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    (out/'sources.json').write_text(json.dumps(snapshot,indent=2),encoding='utf-8')
args = [sys.executable, '-B']
if suite in ('accepted','rejected'):
    args += ['run.py','replay-v41','--fixture',suite,'--check-expected','--output',str(out/'result.json')]
elif suite == 'equivalence':
    args += ['verify_equivalence.py']
else:
    if suite=='factor':
        folder /= 'factor_research'
    if suite=='pme':
        folder /= 'position_engine'
    args += ['-m','pytest','tests','-q','--tb=short','--basetemp',str(out/'temp'),'--junitxml',str(out/'tests.xml')]
with (out/'stdout.log').open('wb') as f:
    result=subprocess.run(args,cwd=folder,stdout=f,stderr=subprocess.STDOUT,env=env)
if suite=='equivalence' and result.returncode==0:
    (out/'result.json').write_bytes((folder/'backtest/results/equivalence.json').read_bytes())
def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()
info={'cwd':str(folder),'command':args,'exit':result.returncode,'python':sys.version,'manifest':sha(base/'source_manifest.json')}
if (out/'tests.xml').exists():
    tests=ET.parse(out/'tests.xml').findall('.//testcase')
    names=sorted(t.get('classname')+'::'+t.get('name') for t in tests)
    info['count']=len(names)
    (out/'cases.txt').write_text('\n'.join(names),encoding='utf-8')
info['hashes']={f.name:sha(f) for f in out.iterdir() if f.is_file()}
(out/'report.json').write_text(json.dumps(info,indent=2),encoding='utf-8')
print(out.name,info.get('count'),info['exit'],info['hashes'].get('result.json'))
sys.exit(result.returncode)
