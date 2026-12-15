"""常駐コンテナ（ECS の Fargate サービス）の起動・停止のページ（Lambda の関数 URL）。
GET /           ページ
POST /api       {"key": ..., "action": "status" | "start" | "stop"}
起動・停止はサービスの desiredCount を 1 / 0 にする（落ちたら ECS が立ち上げ直す）。
環境変数: CLUSTER, SERVICE, LOG_GROUP, CONTROL_KEY（ページで入れる鍵。のちにベースのログインに置き換える）"""
import json, os
import boto3

ecs = boto3.client("ecs")
logs = boto3.client("logs")
CLUSTER, SERVICE, LOG_GROUP = os.environ["CLUSTER"], os.environ["SERVICE"], os.environ["LOG_GROUP"]

PAGE = """<!doctype html><html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>常駐コンテナの操作</title><style>
body{font:14px system-ui,sans-serif;margin:24px;max-width:860px;color:#222}
button{font-size:14px;padding:6px 16px;margin-right:8px}
table{border-collapse:collapse;margin:12px 0}td{padding:3px 10px;border-bottom:1px solid #ddd}
pre{background:#111;color:#ddd;padding:10px;border-radius:6px;white-space:pre-wrap;font-size:12px;min-height:6em}
.st{font-weight:bold}</style></head><body>
<h1>常駐コンテナの操作</h1>
<p>中身は試し用の計算（円周率の桁と素数）。10 秒おきに進み具合をログに出します。</p>
<p>鍵 <input id="key" type="password" size="30"> <button id="btnStart">起動</button><button id="btnStop">停止</button></p>
<table id="tbl"></table>
<h3>最新のログ</h3><pre id="log">（読み込み中）</pre>
<script>
const keyEl = document.getElementById('key');
keyEl.value = localStorage.getItem('ctl_key') || '';
keyEl.onchange = () => localStorage.setItem('ctl_key', keyEl.value);
async function api(action) {
  const r = await fetch('api', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                body: JSON.stringify({key: keyEl.value, action})});
  return r.json();
}
function show(s) {
  if (s.error) { document.getElementById('tbl').innerHTML = '<tr><td>' + s.error + '</td></tr>'; return; }
  const rows = [['サービス', s.service], ['動かす台数（設定）', s.desired], ['動いている', s.running], ['起動中', s.pending],
                ...s.tasks.map((t, i) => ['タスク ' + (i + 1), t.status + (t.started ? '（' + t.started + ' から）' : '')]),
                ['最近の出来事', s.event || '']];
  document.getElementById('tbl').innerHTML = rows.map(([a, b]) => '<tr><td>' + a + '</td><td class="st">' + b + '</td></tr>').join('');
  document.getElementById('log').textContent = s.log.length ? s.log.join('\\n') : '（ログはまだありません）';
}
async function refresh() { show(await api('status')); }
document.getElementById('btnStart').onclick = async () => show(await api('start'));
document.getElementById('btnStop').onclick = async () => show(await api('stop'));
refresh(); setInterval(refresh, 5000);
</script></body></html>"""

def status():
    s = ecs.describe_services(cluster=CLUSTER, services=[SERVICE])["services"][0]
    arns = ecs.list_tasks(cluster=CLUSTER, serviceName=SERVICE, desiredStatus="RUNNING")["taskArns"]
    arns += ecs.list_tasks(cluster=CLUSTER, serviceName=SERVICE, desiredStatus="STOPPED")["taskArns"][:2]
    tasks = []
    if arns:
        for t in ecs.describe_tasks(cluster=CLUSTER, tasks=arns)["tasks"]:
            tasks.append({"status": t["lastStatus"], "started": t["startedAt"].strftime("%H:%M:%S UTC") if t.get("startedAt") else ""})
    lines = []
    st = logs.describe_log_streams(logGroupName=LOG_GROUP, orderBy="LastEventTime", descending=True, limit=1)["logStreams"]
    if st:
        ev = logs.get_log_events(logGroupName=LOG_GROUP, logStreamName=st[0]["logStreamName"], limit=12, startFromHead=False)["events"]
        lines = [e["message"] for e in ev]
    return {"service": s["status"], "desired": s["desiredCount"], "running": s["runningCount"], "pending": s["pendingCount"],
            "tasks": tasks, "event": s["events"][0]["message"] if s["events"] else "", "log": lines}

def handler(event, context):
    path = event.get("rawPath", "/")
    if event.get("requestContext", {}).get("http", {}).get("method") == "GET":
        return {"statusCode": 200, "headers": {"Content-Type": "text/html; charset=utf-8"}, "body": PAGE}
    if path != "/api":
        return {"statusCode": 404, "body": "not found"}
    body = json.loads(event.get("body") or "{}")
    if body.get("key") != os.environ["CONTROL_KEY"]:
        out = {"error": "鍵が違います"}
    else:
        a = body.get("action")
        if a in ("start", "stop"):
            ecs.update_service(cluster=CLUSTER, service=SERVICE, desiredCount=1 if a == "start" else 0)
        out = status()
    return {"statusCode": 200, "headers": {"Content-Type": "application/json; charset=utf-8"},
            "body": json.dumps(out, ensure_ascii=False)}
