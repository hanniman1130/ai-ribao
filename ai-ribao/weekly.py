"""独立周复盘。每周一按北京时间触发一次，资格、开关和七日去重由服务端判断。"""
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import subprocess
import threading
import time

import member

BEIJING = timezone(timedelta(hours=8))
send_lock = threading.Lock()
# 仅重试尚未提交的忙碌会话。不重新索取建议，不把旧建议留到下一天。
BUSY_WINDOW = 5 * 60
BUSY_INTERVAL = 5


# ========= 仅展示服务端实际返回的提议和出处 =========
def location(row):
    origin = row.get("origin")
    if origin == "section":
        return f"第{row['section']}节第{row['paragraph']}段"
    if origin == "option":
        return f"第{row['sourceRound']}轮备选{row['letter']}"
    source = {"chosen": "主动选入", "replacement": "系统换入"}.get(origin)
    return f"第{row['point']}条" + (f"（第{row['sourceRound']}轮{source}）" if source else "")


def message(result):
    proposals = result.get("suggestions", [])
    if result.get("status") != "review" or len(proposals) != 1:
        return None
    item = proposals[0]
    if item.get("field") != "priority_topics" or item.get("add") is not True:
        return None
    sources = {}
    for row in item["evidence"]:
        sources.setdefault(row["date"], location(row))
        if len(sources) == 2:
            break
    if len(sources) < 2:
        return None
    refs = "、".join(f"{day} {pos}" for day, pos in sources.items())
    return f"{result['message']}\n\n{item['reason']}（{refs}）"


def reference_file(scope, thread):
    key = hashlib.sha256((scope + ":" + thread).encode()).hexdigest()
    return member.home / ("weekly-" + key + ".json")


def lookup(scope, thread, text):
    import push
    ref = push.read(reference_file(scope, thread))
    if ref.get("digest") != hashlib.sha256(text.strip().encode()).hexdigest():
        return {"status":"stale"}
    return {"status":"matched", "revision":ref["revision"], "id":ref["id"]}


# ========= 仅用本机时钟等待，不查询日报或创建宿主日任务 =========
def tick(binding, valid, now=None):
    import push
    now = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    if now.weekday() != 0 or (now.hour, now.minute) != (10, 0):
        return "quiet"
    if not valid() or not push.desktop():
        return "quiet"
    # 查询、等待、核验都不占用日报的发送锁。仅在交给宿主前串行核对。
    deadline = time.monotonic() + BUSY_WINDOW
    proposal = member.rpc("brief_preferences", {"request": {"action": "due"}})
    text = message(proposal)
    if not text:
        return "quiet"

    def can_send():
        return valid() and time.monotonic() < deadline and push.desktop()

    while can_send():
        outcome = push.conversation(binding, text, weekly_guard=can_send)
        if outcome == "confirmed" and valid():
            # 仅保存原提议编号和文字摘要，不保留偏好原文。
            item = proposal["suggestions"][0]
            push.write(reference_file(binding["scope"], binding["thread"]),
                       dict(digest=hashlib.sha256(text.strip().encode()).hexdigest(),
                            revision=proposal["revision"], id=item["id"]))
        if outcome != "busy":
            return outcome
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(BUSY_INTERVAL, remaining))
    return "quiet"


def start(binding, valid):
    def run():
        triggered_day = None
        while valid():
            now = datetime.now(BEIJING)
            if now.weekday() == 0 and (now.hour, now.minute) == (10, 0) and triggered_day != now.date():
                triggered_day = now.date()
                try:
                    tick(binding, valid, now)
                except (OSError, ValueError, KeyError, http.client.HTTPException, subprocess.SubprocessError):
                    # 暂时不可用时保持静默。不重复索取已提交的提议。
                    pass
            target = now.replace(hour=10, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
            if target <= now:
                target += timedelta(days=7)
            time.sleep(min(30, max(1, target.timestamp() - time.time())))

    threading.Thread(target=run, daemon=True, name="weekly-review").start()
