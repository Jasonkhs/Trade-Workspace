"""在临时页面验证当前看板的风险试算，所有输入仅供测试。"""

from pathlib import Path
import subprocess
import tempfile
import json
import hashlib
import urllib.request

base = Path(__file__).resolve().parent
html = urllib.request.urlopen("http://127.0.0.1:8766/", timeout=5).read()
assert html == (base.parent / "okx_V4.2/dashboard/offline.html").read_bytes()
status = urllib.request.urlopen("http://127.0.0.1:8766/api/status", timeout=5).read()
assert json.loads(status)["data"]["blocked"] is True
# 复用只读接口的本地快照，避免 file 页面跨域访问。
page = html.decode().replace(
    "<script>",
    "<script>window.fetch=async()=>new Response("
    + json.dumps(status.decode())
    + ");</script><script>",
    1,
)
test = """
<script>
const panel=document.querySelector('#risk-panel');
panel.open=true;
const fields=[...document.querySelectorAll('#risk-fields input')].filter(f=>!['risk-margin-pct','risk-available','risk-tier'].includes(f.id));
const save=document.querySelector('#risk-save');
const errors=document.querySelector('#risk-errors');
let count=0;
function check(ok){if(!ok)throw Error('case '+count);count++;document.body.dataset.check=count}
function fill(values){
  fields.forEach((f,i)=>f.value=values[i]);
  fields[0].dispatchEvent(new Event('input',{bubbles:true}));
}
const sample=['5','0.5','150','2','4','6','25','60','15'];
check(fields.length===9 && save.disabled);
const example=document.querySelector('#risk-example');
const stress=document.querySelector('#risk-stress');
example.click();
check(!save.disabled && example.disabled && !stress.hidden);
check(fields.map(f=>f.value).join(',')==='50,0.25,15,1,2,3,50,180,120');
const change=(id,value)=>{
  const input=document.getElementById('risk-'+id);
  input.value=value;
  input.dispatchEvent(new Event('input',{bubbles:true}));
};
check(stress.textContent.includes('193.37') && stress.textContent.includes('145.0275'));
change('tier','2');
check(save.disabled);
change('tier','50');
change('available','0');
check(save.disabled);
change('available','11.60');
check(save.disabled);
change('available','5000');
change('margin-pct','15');
check(!save.disabled && stress.textContent.includes('580.11'));
change('margin-pct','0');
check(save.disabled);
change('margin-pct','5');
check(!save.disabled);
change('available','11.6022');
check(!save.disabled && stress.textContent.includes('11.6022'));
change('available','11.6021');
check(save.disabled);
change('available','193.37');
check(!save.disabled && stress.textContent.includes('193.37'));
change('available','193.3699');
check(!save.disabled && stress.textContent.includes('145.0275') && !stress.textContent.includes('193.37 USDT'));
change('available','5000');
change('tier','1.5');
check(save.disabled);
change('tier','50');
check(document.querySelector('#risk-highwater').textContent.includes('5,044.00'));
fields[0].value='50.01';
fields[0].dispatchEvent(new Event('input',{bubbles:true}));
check(save.disabled && stress.hidden);
fields[0].value='50';
fields[0].dispatchEvent(new Event('input',{bubbles:true}));
check(['1.22','580.11','12.414354','29.817654','0.61','6.207177'].every(x=>stress.textContent.includes(x)));
fill(['2','0.0001','15','1','2','3','50','180','120']);
check(stress.textContent.includes('不足一档'));
fill(['2','0.25','1','1','2','3','50','180','120']);
check(stress.textContent.includes('0.10 张'));
document.querySelector('#risk-clear').click();
check(!example.disabled && stress.hidden && stress.textContent==='');
for (const [index,bad] of [[0,'0.99'],[1,'1e3'],[1,'-1'],[1,'NaN'],[1,'7'],[2,'501'],[3,'4'],[4,'6'],[5,'101'],[6,'100'],[6,'0'],[7,'1.5'],[8,'0'],[1,'0.00001']]){
 const v=sample.slice();v[index]=bad;fill(v);check(save.disabled && errors.textContent.length>0);
}
fill(sample);
check(!save.disabled && !errors.textContent);
const out=document.querySelector('#risk-preview').textContent;
check(['25.00','6.25','300.00','7,500.00'].every(x=>out.includes(x)));
let blob;
URL.createObjectURL=b=>{blob=b;return 'blob:offline'};
HTMLAnchorElement.prototype.click=function(){};
save.click();
blob.text().then(text=>{
 const draft=JSON.parse(text);
 check(draft.margin_mode==='cross');
 check(draft.leverage_policy.method==='minimum_margin_fit' && draft.leverage_policy.simulation_only===true);
 check(draft.leverage_policy.margin_budget_pct==='5' && draft.leverage_policy.tier_cap==='50' && draft.leverage_policy.available_usdt==='5000');
 check(draft.approved===false && draft.trading_enabled===false && draft.parameters.trade_pct==='0.5');
 document.querySelector('#risk-clear').click();
 check(fields.every(f=>!f.value) && save.disabled);
 fill(sample);
 setTimeout(()=>{
  check(!save.disabled && fields[1].value==='0.5');
  check(document.documentElement.scrollWidth<=innerWidth);
  document.title='PASS-'+count;
 },5400);
});
</script>"""
chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
report = {"sha256": hashlib.sha256(html).hexdigest()}
for width in (1440, 390):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        p = Path(temp) / "page.html"
        p.write_text(page.replace("</body>", test + "</body>"), encoding="utf8")
        r = subprocess.run(
            [
                chrome,
                "--headless=new",
                "--disable-background-networking",
                "--disable-sync",
                "--no-first-run",
                "--disable-extensions",
                "--disable-gpu",
                "--user-data-dir=" + temp,
                "--host-resolver-rules=MAP * ~NOTFOUND",
                "--window-size=" + str(width) + ",1600",
                "--virtual-time-budget=6500",
                "--dump-dom",
                p.as_uri(),
            ],
            capture_output=True,
            timeout=30,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        title = r.stdout.decode().split("<title>")[1].split("</title>")[0]
        print(width, title)
        if title != "PASS-44":
            print(r.stdout.decode().split("<body")[1][:120])
            print(r.stdout.decode().split('id="risk-stress"')[1][:530])
        assert title == "PASS-44", r.stderr[-300:]
        report[width] = title
(base / "charter-browser.json").write_text(
    json.dumps(report, indent=2), encoding="utf8"
)
