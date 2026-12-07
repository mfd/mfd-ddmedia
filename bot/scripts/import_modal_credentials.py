"""Move modal setup credentials into secrets.env; no values are printed."""
from pathlib import Path
import os
import subprocess
import tomllib
from dotenv import dotenv_values
root=Path(__file__).resolve().parents[2]
config=Path.home()/'.modal.toml'
profiles=tomllib.loads(config.read_text())
profile=next((v for v in profiles.values() if isinstance(v,dict) and v.get('active')),None)
if not profile: raise SystemExit('No active Modal profile')
values={'MODAL_TOKEN_ID':profile['token_id'],'MODAL_TOKEN_SECRET':profile['token_secret']}
env=root/'secrets.env'
text=env.read_text()
lines=[line for line in text.splitlines() if line.partition('=')[0] not in values]
lines += [key+'='+value for key,value in values.items()]
tmp=env.with_name('.secrets.env.new')
fd=os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
with os.fdopen(fd,'w') as stream: stream.write('\n'.join(lines)+'\n')
os.replace(tmp,env)
subprocess.run(['bash',str(root/'bot/scripts/modal_cli.sh'),'app','list'],check=True,stdout=subprocess.DEVNULL)
config.unlink()
print('Modal credentials stored in project secrets.env; separate Modal config removed.')
