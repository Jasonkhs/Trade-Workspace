"""从实际验收 JSON 投影场景视图，通过本地 HTTP 只读服务截取页面。"""
import json
from pathlib import Path
import sqlite3
import sys
import threading
import tempfile
import subprocess
from contextlib import closing

base = Path(__file__).resolve().parent
sys.path.insert(0, str(base.parent / "okx_V4.2"))
from dashboard.offline import make_server, build_status

run = Path(sys.argv[1]).resolve()
out = base / "screens" / run.name
out.mkdir(parents=True, exist_ok=True)
edge = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

def capture(db, name):
    status = build_status(db)
    assert status['ok'] and status['readonly']
    with make_server(db, port=0) as server, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        target = out / (name + ".png")
        try:
            result=subprocess.run([edge, "--headless=new", "--disable-background-networking",
                "--disable-sync","--no-first-run","--disable-extensions","--disable-gpu",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                "--user-data-dir="+profile, "--window-size=1480,1820",
                "--virtual-time-budget=2400","--screenshot="+str(target),
                f"http://127.0.0.1:{server.server_port}/"], timeout=35,
                creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, check=True)
            if not target.exists():
                print(result.stderr[-800:])
            assert target.stat().st_size > 20000
            print(target.name,target.stat().st_size)
        finally:
            server.shutdown()
            thread.join()

capture(run/"monitor.sqlite3","summary")
for name in ("04","06","14"):
    r=json.loads((run/name/"result.json").read_bytes())
    snap={"mode":"offline","blocked":True,"state":"RECOVERY","market_ms":None,
          "reconciliation":"pending","protection":"未核验","alerts":[],"differences":[],
          "reasons":["离线场景证据投影，禁止发单"],"cycle_id":"scenario-"+name,
          "scenario_results":[json.loads((run/"summary.json").read_bytes())["scenarios"][int(name)-1]]}
    if name=="04":
        snap["differences"]=[b["batch_id"]+" / "+", ".join(b["difference_codes"]) for b in r["batches"]]
        snap.update(reconciliation="mismatch",protection="保护配置存在差异，请核对原始快照")
    if name=="06":
        snap["reasons"]+=json.loads((run/"11"/"result.json").read_bytes())["runtime_migration"]["retained"]
        snap["alerts"]=[i["name"] for i in r["checks"] if i["ok"]]
    if name=="14":
        snap["alerts"]=[a['alert_id']+" / "+a['status']+" / 补发 "+str(a["resends"]) for a in r["evidence"]["alerts"]]
    db=out/(name+".db")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("create table v42_monitor(id integer primary key,payload text)")
        conn.execute("insert into v42_monitor values(1,?)",(json.dumps(snap),))
        conn.commit()
    capture(db,name)

