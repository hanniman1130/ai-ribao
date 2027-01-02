"""会员内测客户端。只通过 HTTPS 登录和取件，不读取本机星球 CLI。"""
import hashlib
import errno
from contextlib import contextmanager
from contextvars import ContextVar
import re
import json
import os
import secrets
import subprocess
import sys
import time
import http.client
import urllib.error
import urllib.parse
import urllib.request
from datetime import date as calendar_date, datetime, timedelta, timezone
from pathlib import Path

endpoint = "https://101.42.42.153/ribao-verify9/"
home = Path.home() / ".local/share/ai-ribao-review9"
credential = home / "session"
_RENEWAL_ID = ContextVar("renewal_id", default=None)
_FIRST_WIRE = ContextVar("first_wire", default=None)
_DELIVERY_WIRE = ContextVar("delivery_wire", default=None)

WELCOME = """欢迎使用「AI日报·个性化版」！我会根据你的个人偏好，每天从黄开昭的AI日报中，挑出最多3条你可能最关心的内容。

为了更好地了解你，想先问问：

**① 最近在忙什么，或者有什么想解决的问题？工作、学习、生活都可以。**

比如，我在做 AI 教育产品，最近想提高用户留存。或者，我想用 AI 帮自己学好英语。也可以直接告诉我你关注的领域。

**② 让你的AI助手帮忙整理**

如果你有简历、近期项目说明或AI分身资料，也可以让你的AI助手帮忙提炼个人偏好。

回复「2」，我会给你一段可以直接复制给AI助手的提示词。

**③ 先领一期看看**

如果暂时没想好，也可以回复「3」，先领一期通用推荐的日报看看。30天内首次补充个人偏好，还可以免费重做这一期。"""

AUTH_HINT = "授权完成后，请回到这个对话，我会继续引导你设置阅读偏好。如果没有自动继续，回复「已授权」即可。"
RECEIVE_NOTE = "开启即时接收后，每天都会自动收到最新日报。"
LOGIN_PROMPT = "登录 AI 日报，帮我设置阅读偏好，授权这个对话即时接收日报。"
INSTALL_GUIDE = f"""✅「AI日报·个性化版」已安装成功！

接下来，请直接复制并发送下面这句话：

> {LOGIN_PROMPT}

完成知识星球会员身份验证后，就可以开始设置你的个人阅读偏好了。

以后每天的个性化 AI 日报，也会发到这个对话里。"""


def install_guide():
    """只读核对引导，安装位置与是否首次安装由安装助手确认。"""
    base = Path(__file__).resolve().parent
    required = ("SKILL.md", "member.py", "push.py", "weekly.py", "让我的AI助手整理偏好.md")
    if not all((base / name).is_file() for name in required):
        return "安装文件不完整，请按《安装说明.md》核对。"
    if credential.exists() or (home / "push.json").exists():
        return "检测到已有登录或接收配置，请按《安装说明.md》保留原有设置。"
    try:
        skill = (base / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return "无法读取已安装的 SKILL.md，请检查文件和读取权限。"
    if INSTALL_GUIDE not in skill:
        return "安装目录里的引导语版本不一致，请按《安装说明.md》核对文件。"
    return INSTALL_GUIDE


def login_hint(args):
    # 只有本人明确手动取报才准备官网链接，不代替本人授权。
    if args == ["get_personalized_brief"] and not sys.stdin.isatty():
        try:
            request_args = json.load(sys.stdin)
        except (ValueError, OSError):
            return "请先登录"
        if (not isinstance(request_args, dict) or request_args.get("automatic")
                or "previous" in request_args or request_args.get("redo")
                or set(request_args)-{"date","automatic","redo"}):
            return "请先登录"
    elif not args or args[0] != "get":
        return "请先登录"
    if (home / "push.json").exists():
        return "请先在原收件对话登录 AI 日报，保留原有接收设置。"
    return login_request(None)


class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def call(path, data=None, token=None, connected=None, timeout=195):
    if sys.platform == "darwin" and not os.environ.get("SSL_CERT_FILE"):
        try:
            import certifi
            os.environ["SSL_CERT_FILE"] = certifi.where()
        except ImportError:
            pass
    pending_scope,counts=None,[]
    headers = {"Content-Type": "application/json"}
    if path in ("refresh","logout") and _RENEWAL_ID.get():
        headers["X-AI-Ribao-Renewal-Id"]=_RENEWAL_ID.get()
        headers["X-AI-Ribao-Release"]="V1.0.0.031"
    if path in ("mcp","receipt","online","highlights","automatic/reserve","first/recover","pause-notice"):
        headers["X-AI-Ribao-Release"]="V1.0.0.031"
        headers["X-AI-Ribao-Capabilities"]=CAPABILITIES
        if path=="pause-notice":
            headers["X-AI-Ribao-Host"]=_HOST.get()
        wire = _DELIVERY_WIRE.get()
        if wire and path in ("receipt","automatic/reserve") and data is wire[2]:
            headers["X-AI-Ribao-Delivery-Path"] = wire[1]
            if wire[3] is not None:
                headers["X-AI-Ribao-Collection-Id"] = wire[3]
        if path in ("receipt","highlights"):
            headers["X-AI-Ribao-Host"]=_HOST.get()
            capable=_HOST.get()=="codex" and (_IN_RECEIVER or os.environ.get("CODEX_THREAD_ID"))
            headers["X-AI-Ribao-Display"]="match-v1" if capable else "prepared"
            code=_DISPLAY_DIAGNOSTIC.get()
            if (isinstance(data,dict) and data.get("stage" if path=="highlights" else "status")=="unknown"
                    and code in ("not_final","not_found","mismatch","ended","thread_changed","queue_timeout","host_error")):
                headers["X-AI-Ribao-Display-Reason"]=code
        if path=="mcp":
            headers["X-AI-Ribao-Host"]=_HOST.get()
            first=_FIRST_WIRE.get()
            params=data.get("params",{}) if isinstance(data,dict) else {}
            if first and params.get("name")==first[0] and params.get("arguments") is first[1]:
                key="Selector" if first[0]=="brief_preferences" else "Ticket"
                headers["X-AI-Ribao-First-"+key]=first[3]
                if key=="Selector" and first[4]:
                    headers["X-AI-Ribao-First-Operation"]=first[4]
            pending_scope,counts=_meter_pending(data,token)
            if counts:
                headers["X-AI-Ribao-Counts"]=json.dumps(counts,separators=(",",":"))
            metadata=swap_metadata(data)
            if metadata:
                headers.update(metadata)
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(endpoint + path, json.dumps(data or {}).encode(), headers)
    with urllib.request.build_opener(Direct).open(request, timeout=timeout) as response:
        if connected:
            connected()
        if counts:
            _meter_confirm(pending_scope,counts,response.headers.get("X-AI-Ribao-Counts-Ack"))
        if response.headers.get_content_type() == "text/plain":
            return response.read().decode()
        return json.load(response)


def login_path():
    return home / "login-pending.json"


def clear_link():
    login_path().unlink(missing_ok=True)


def check_storage():
    # 预演实际保存所需的创建、写入、原子替换及清理。不得改动已有 session。
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    source, dest = [home / (".probe-" + secrets.token_hex(16)) for _ in range(2)]
    try:
        for path in (source, dest):
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
                f.write(b"1")
        source.replace(dest)
    finally:
        source.unlink(missing_ok=True)
        dest.unlink(missing_ok=True)


def storage_error():
    return {"status":"storage_unavailable",
            "message":"还不能在这台电脑上保存登录信息。请允许 AI 日报写入自己的本地目录，再继续登录。"}


def authorized_url(start):
    url = start.get("url")
    ticket = start.get("ticket")
    if (not isinstance(url,str) or not isinstance(ticket,str) or not ticket
            or re.search(r'[\s\x00-\x1f\x7f<>\\]',url)):
        raise ValueError("授权地址异常")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "garden.zsxq.com":
        raise ValueError("授权地址异常")
    # 仅展示服务返回的本次官网入口。杜绝把登录 ticket 或凭证拼进提示。
    for part in (parts.query, parts.fragment):
        if any(k.lower() in ("ticket","token","access_token","refresh_token","client_secret","authorization")
               or v == ticket for k,v in urllib.parse.parse_qsl(part, keep_blank_values=True)):
            raise ValueError("授权地址异常")
    if ticket in urllib.parse.unquote(parts.path).split("/"):
        raise ValueError("授权地址异常")
    return url


def session_mark():
    return hashlib.sha256(credential.read_bytes()).hexdigest() if credential.is_file() else None


def pending_login():
    try:
        data=json.loads(login_path().read_text(encoding="utf-8"))
        if (isinstance(data,dict) and isinstance(data.get("created"),(int,float))
                and 0 <= time.time()-data["created"] < 270 and data.get("session")==session_mark()):
            return data
    except (OSError,ValueError):
        pass
    return {}


def login_link(instant=False, *, manual=False, local_origin=None):
    if refresh_blocked():
        if membership_blocked():
            return membership_reply()
        return {"status":"login_required","message":"请在原对话用原账号重新登录 AI 日报。"}
    thread = local_origin or os.environ.get("CODEX_THREAD_ID","")
    if instant and not thread:
        return {"status":"thread_required","message":"请在准备接收日报的 Codex 对话里设置即时接收。"}
    try:
        check_storage()
    except OSError:
        return storage_error()
    pending=pending_login()
    if pending and pending.get("thread")!=thread:
        return {"status":"login_elsewhere","message":"已有登录正在进行，请回到发起授权的对话继续。"}
    if not pending:
        clear_link()
        before = session_mark()
        start=call("start")
        url=authorized_url(start)
        pending=dict(created=time.time(), thread=thread, session=before, url=url, ticket=start["ticket"])
    url=authorized_url(pending)
    if instant is not None or manual:
        pending.update(instant=bool(instant) and not manual,
                       manual=manual or (not instant and pending.get("manual",False)))
    else:
        pending.setdefault("instant",False)
    # 已有本机选择的设备先等登录后判定账号，不能在未辨明账号时反复提示。
    include=(thread_mark() and not pending["instant"] and not pending.get("manual")
             and not pending.get("offered") and not (home/"delivery-choice").exists()
             and not (home/"push.json").exists() and not setup_path().exists())
    if include:
        pending["offered"]=True
    import push
    try:
        push.write(login_path(),pending)
    except OSError:
        return storage_error()
    message=f"还未登录 AI 日报。请打开[知识星球官方授权页](<{url}>)，核对账号并授权。"
    message+="\n\n"+AUTH_HINT
    note=RECEIVE_NOTE if pending["instant"] else LOGIN_OFFER if include else ""
    return {"status":"authorization_required","message":message+("\n\n"+note if note else "")}


def finish_link(local_origin=None):
    pending=pending_login()
    if not pending or not pending.get("ticket"):
        clear_link()
        return {"status":"login_expired","message":"没有可继续的登录，请重新获取授权链接。"}
    if pending.get("thread")!=(local_origin or os.environ.get("CODEX_THREAD_ID","")):
        return {"status":"login_elsewhere","message":"请回到发起授权的对话继续。"}
    try:
        check_storage()
    except OSError:
        return storage_error()
    def current_ticket():
        current=pending_login()
        # 等待官网时允许在原对话变更接收选择，不跨账号或复用其他票据。
        if all(current.get(k)==pending.get(k) for k in ("thread","ticket","url","created","session")):
            pending.update(current)
            return True
        return False
    for _ in range(90):
        if not current_ticket():
            break
        try:
            result=call("finish",token=pending["ticket"])
        except urllib.error.HTTPError as error:
            if not _membership_error(error):
                raise
            if not current_ticket() or session_mark()!=pending.get("session"):
                return {"status":"login_elsewhere"}
            clear_link()
            return membership_reply(first=True)
        if result.get("token"):
            if not current_ticket():
                break
            try:
                cancel_setup()
                _save_login(result,local_origin or thread_mark(),pending.get("session"))
            except OSError:
                return {"status":"login_not_saved","message":"官网已授权，但本机未能保存登录。请先检查本机写入权限，暂时不要重复授权。"}
            clear_link()
            try:
                if pending.get("manual"):
                    remember_choice(account_scope(),"manual")
                elif pending.get("offered") and not pending["instant"]:
                    remember_choice(account_scope(),"offered",once=True)
            except OSError:
                return {"status":"choice_unavailable","message":"已登录，未开启自动送达。请检查本机目录写入权限。"}
            return {"status":"logged_in","instant":pending["instant"]}
        if result.get("status") in ("denied","expired","rejected","canceled"):
            break
        time.sleep(3)
    if login_path().exists():
        try:
            if json.loads(login_path().read_text(encoding="utf-8"))==pending:
                clear_link()
        except ValueError:
            pass
    return {"status":"login_expired","message":"本次登录已取消或超时。需要登录时，请重新获取授权链接。"}


def login():
    # 兼容旧命令。新版 Skill 分两次调用，让助手先把链接发到对话中。
    result=login_link()
    if result["status"]!="authorization_required":
        return result
    print(result["message"],flush=True)
    result=finish_link()
    return "已登录" if result["status"]=="logged_in" else result


def login_error(exc):
    if not temporary_error(exc):
        raise exc
    return {"status":"login_unavailable",
            "message":"这次登录还没完成，暂时无法连接日报服务。请稍后再试。"}


def login_request(instant=False, *, manual=False):
    if credential.is_file():
        if refresh_blocked():
            if membership_blocked():
                return membership_reply()
            return {"status":"login_required","message":"请在原对话说「帮我用原账号重新登录 AI 日报」。无需重装。"}
        if manual:
            return keep_manual("manual")
        if instant and setup_path().exists():
            return main(["push","continue"])
        return {"status":"already_logged_in","message":"本机已有登录，先检查原有接收方式和阅读偏好。"}
    try:
        return login_link(instant,manual=manual)
    except (OSError,http.client.HTTPException) as exc:
        return login_error(exc)


def save(result, *, login_origin=None, renew_family=None, renew_scope=None):
    # 只在本机保留发起授权的会话摘要。它不代表接收授权。
    local = {k:result[k] for k in ("token", "refresh", "scope") if k in result}
    if login_origin:
        local["login_origin"] = login_origin
    if renew_family:
        local["renew_family"]=renew_family
        if renew_scope!=local["scope"]:
            local["renew_scope"]=renew_scope
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = home / secrets.token_hex(16)
    try:
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as f:
            json.dump(local, f)
        tmp.replace(credential)
    finally:
        tmp.unlink(missing_ok=True)


# 仅在本机记录该会员的当期取件状态。下载和提交不代表会话已展示。
def today():
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def account_scope():
    raw = credential.read_bytes()
    session = json.loads(raw or b"{}")
    return session.get("scope") or hashlib.sha256(raw).hexdigest()


def setup_path():
    return home / "push-setup.json"


def cancel_setup():
    setup_path().unlink(missing_ok=True)


def temporary_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (502, 503, 504)
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException))


# 本机选项按账号分开，仅记录展示或选择。任何记录本身都不是启用权限。
LOGIN_OFFER = RECEIVE_NOTE+"回复阅读偏好时加上「开启自动送达」即可授权。只想自己来领，可以说「只手动领取」。"
DELIVERY_OFFER = "想第一时间在这个对话收到日报，回复「开启自动送达」即可。"


def thread_mark():
    import uuid
    try:
        return hashlib.sha256(uuid.UUID(os.environ.get("CODEX_THREAD_ID","")).bytes).hexdigest()
    except ValueError:
        return None


def choice_path(scope):
    return home / "delivery-choice" / (hashlib.sha256(scope.encode()).hexdigest()+".json")


def remember_choice(scope,kind,once=False):
    """并发下只展示一次。写入时不保存明文账号、会话、偏好或正文。"""
    import push
    path=choice_path(scope)
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    data={"kind":kind}
    if kind=="offered":
        data["thread"]=thread_mark()
    if once:
        try:
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(data,f)
    else:
        push.write(path,data)
    return True


def fixed_schedule(schedule):
    return (schedule.get("explicit_time") or schedule.get("legacy_schedule")
            or schedule.get("mode")=="scheduled" or schedule.get("delivery_mode")=="scheduled")


def allows_instant(schedule):
    # 老网关只返回 enabled 及参考时间，时间本身不说明用户选择了定时。
    if not isinstance(schedule,dict) or schedule.get("enabled") is not True:
        return False
    if fixed_schedule(schedule) or any(schedule.get(key) for key in (
            "paused","manual_only","stopped","declined","delivery_opt_out")):
        return False
    if schedule.get("mode") not in (None,"default","instant","push"):
        return False
    return schedule.get("delivery_mode") in (None,"default","instant","push")


def can_offer(schedule, *, accepting=False):
    return (allows_instant(schedule) and not schedule.get("push_bound")
            and (accepting or not schedule.get("offer_shown")))


def still_current(scope):
    try:
        return account_scope()==scope
    except (OSError,ValueError,AttributeError):
        return False


def offer_once(scope):
    """只在可确认、尚未选择的账号上提示。查询失败不影响本次操作。"""
    import push
    def eligible():
        return (thread_mark() and still_current(scope) and not push.config.exists()
                and not setup_path().exists() and not login_path().exists() and not choice_path(scope).exists())
    try:
        if eligible():
            schedule=request("schedule",{"action":"show"},timeout=4)
            if can_offer(schedule) and eligible():
                return remember_choice(scope,"offered",once=True)
    except (OSError,ValueError,KeyError,http.client.HTTPException):
        pass
    return False


def manual_result(payload, *, locked=False):
    """只在用户主动领取当期时补一次授权引导。原稿、tail、账本及回执不变。"""
    scope=account_scope()
    if "resume_first" in payload:
        if locked:
            return _resume_first(scope,payload)
        with delivery_gate(scope,foreground=True) as acquired:
            return _resume_first(scope,payload) if acquired else {"status":"first_busy"}
    report=tool("get_personalized_brief",payload)
    if (isinstance(report,dict) and report.get("status")=="ready"
            and report.get("message_markdown") and not payload.get("automatic")
            and not payload.get("previous") and not payload.get("redo")
            and payload.get("date","latest") in ("today","latest",today()) and offer_once(scope)):
        report=DELIVERY_OFFER+"\n\n"+report["message_markdown"]
    if not still_current(scope):
        return {"status":"account_mismatch","message":"当前登录已变化，请先确认领取账号。"}
    return report


def accept_offer():
    import push
    scope=account_scope()
    thread=thread_mark()
    offered={"kind":"offered","thread":thread}
    if not thread or push.read(choice_path(scope))!=offered:
        return {"status":"no_offer","message":"请在收到引导的原账号、原对话里授权即时接收。"}
    if push.config.exists() or setup_path().exists():
        return {"status":"setup_changed","message":"已有接收设置，请核对当前接收状态。"}
    return activation_reply(push.install(os.environ["CODEX_THREAD_ID"],offer_scope=scope))


def activation_reply(result):
    if result.get("status")=="active" and result.get("recovery") is True:
        result["message"]="已开启自动送达。以后日报一准备好，我就会发到这个对话里。"
    elif result.get("status")=="idle":
        result["message"]="这个对话已设为收件对话。今天的日报已领过，接收程序正在等待下一期。"
    return result


def checked_release():
    """安装助手已对照成品逐文件核验。再拦住缺件和混用旧入口的情况。"""
    import push
    base=Path(__file__).resolve().parent
    try:
        if not all((base/n).is_file() for n in ("SKILL.md","member.py","push.py","weekly.py","让我的AI助手整理偏好.md")):
            return False
        skill=(base/"SKILL.md").read_text(encoding="utf-8")
        return (push.RELEASE=="V1.0.0.031" and push.VERSION=="push3-fix36"
                and Path(push.__file__).resolve()==base/"push.py"
                and f"版本 {push.RELEASE}（{push.VERSION}）" in skill
                and INSTALL_GUIDE in skill and RECEIVE_NOTE in skill
                and AUTH_HINT in skill and "member.py login-resume" in skill)
    except (OSError,ValueError,AttributeError):
        return False


def after_package(new):
    """仅供安装助手核实本轮本人明确授权后调用，不接收或记录原始聊天。"""
    import push
    if not checked_release():
        return {"status":"package_mismatch","message":"安装文件不完整或版本不一致，请核对后再继续。"}
    if not thread_mark():
        return {"status":"thread_required","message":"请在准备接收日报的 Codex 对话里继续。"}
    if new:
        if credential.exists() or push.config.exists() or setup_path().exists():
            return {"status":"existing_setup","message":"本机已有登录或接收设置，已保留，请先核对。"}
        if pending_login().get("manual"):
            return {"status":"manual","message":"已保留只手动领取的选择。"}
        result=login_request(True)
        if result.get("status")=="authorization_required":
            result["message"]="✅「AI日报·个性化版」已安装成功！\n\n"+result["message"].removeprefix("还未登录 AI 日报。")
        return result

    # 升级不发起登录、不设置偏好或取报。绑定受已有授权、账号和会话共同约束。
    if not credential.is_file():
        return {"status":"login_required","message":"已更新文件，当前没有有效登录，请先登录 AI 日报。"}
    if login_path().exists():
        return {"status":"login_pending","message":"登录状态仍在变化，请先完成原来的授权。"}
    scope=account_scope()
    thread=os.environ["CODEX_THREAD_ID"]
    if push.config.exists():
        binding=push.read(push.config)
        if not isinstance(binding,dict) or binding.get("scope")!=scope or binding.get("thread")!=thread:
            return {"status":"setup_mismatch","message":"已有其他账号或对话的接收设置，未改绑。"}
        # 原有进程的安全重载由标准升级流程负责；不重复安装或覆盖原绑定。
        return push.status()
    if setup_path().exists():
        return activation_reply(push.install(thread,resume=True))
    if choice_path(scope).exists():
        choice=push.read(choice_path(scope))
        if isinstance(choice,dict) and choice.get("kind")=="offered":
            return accept_offer()
        return {"status":"setup_changed","message":"已有送达选择，已保留原设置，请先核对。"}
    return activation_reply(push.install(thread,upgrade_scope=scope))


def keep_manual(kind):
    import push
    if not credential.is_file():
        pending=pending_login()
        if pending:
            if pending.get("thread")!=os.environ.get("CODEX_THREAD_ID",""):
                return {"status":"login_elsewhere"}
            pending.update(instant=False,manual=True,offered=False)
            push.write(login_path(),pending)
            return {"status":"manual"}
        return {"status":"login_required"}
    if push.config.exists():
        return {"status":"already_bound","message":"已有本机绑定，停止本机接收请使用原来的停止操作。"}
    cancel_setup()
    remember_choice(account_scope(),kind)
    return {"status":kind}


def receipt_path(scope, day):
    return home / "receipts" / hashlib.sha256(scope.encode()).hexdigest() / (day + ".json")


def delivery_mark(proof):
    return hashlib.sha256(json.dumps(proof, sort_keys=True, separators=(",",":")).encode()).hexdigest()


def record(scope, day, status, *, proof=None):
    if day != today():
        return
    path = receipt_path(scope, day)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix("." + secrets.token_hex(8))
    row=dict(day=day,status=status)
    if proof is not None:
        row["delivery_mark"]=delivery_mark(proof)
    tmp.write_text(json.dumps(row),encoding="utf-8")
    tmp.replace(path)


def received(scope, day):
    try:
        state = json.loads(receipt_path(scope, day).read_text(encoding="utf-8"))
        return state.get("day") == day and state.get("status") in ("collected", "confirmed")
    except (OSError, ValueError, AttributeError):
        return False


def _session():
    # Read the scope and both credentials from ONE snapshot. An old account
    # without a scope keeps its original receipt directory after the first refresh.
    raw=credential.read_bytes()
    state=json.loads(raw)
    if not isinstance(state,dict) or not _valid_secret(state.get("token")):
        raise ValueError("invalid local login")
    digest=hashlib.sha256(raw).hexdigest()
    scope=state.get("scope") or digest
    return state,scope,state.get("renew_family") or digest


def _valid_secret(value):
    return isinstance(value,str) and 0<len(value)<=8192 and value.isascii() and value.isprintable() and " " not in value


def _save_login(result,origin,expected):
    # Login, refresh and logout serialize only credential changes. Never hold
    # this lock while waiting for the user or fetching a daily issue.
    with process_gate(home/"renew.lock",foreground=True) as acquired:
        if not acquired or session_mark()!=expected:
            raise OSError("login changed")
        save(result,login_origin=origin)


class RefreshRejected(urllib.error.HTTPError):
    """Only a definitive rejection at the device refresh endpoint."""
    def __init__(self):
        super().__init__("",401,"device login rejected",{},None)
        self.close()


class MembershipRequired(RefreshRejected):
    """Gateway has explicitly confirmed that this login lacks membership."""
    def __init__(self):
        urllib.error.HTTPError.__init__(self,"",403,"membership required",{},None)
        self.close()


def _membership_error(exc):
    # Only the authenticated gateway response carries this signal. Never parse
    # article text, profile content, a bare 403, or data from the host as proof.
    if isinstance(exc,MembershipRequired):
        return True
    if not isinstance(exc,urllib.error.HTTPError) or exc.code!=403:
        return False
    def unique(pairs):
        if len(pairs)!=len(dict(pairs)):
            raise ValueError("duplicate field")
        return dict(pairs)
    try:
        raw=exc.read(4097)
        data=json.loads(raw,object_pairs_hook=unique) if len(raw)<=4096 else None
        return isinstance(data,dict) and data.get("code")=="membership_required"
    except (OSError,ValueError,TypeError,AttributeError,RecursionError,http.client.HTTPException):
        return False
    finally:
        exc.close()


def membership_blocked():
    try:
        state=_renewal_state(_session()[0])
        return state.get("rejected") is True and state.get("reason")=="membership_required"
    except (OSError,ValueError):
        return False


def membership_reply(*,first=False,automatic=False):
    if first:
        text=("当前登录的知识星球账号没有「黄开昭的AI日报」有效会员资格。"
              "请确认是否使用了加入星球时的账号。如果会员已到期，续费后再告诉我「登录 AI 日报」即可。")
    else:
        text=("你的 AI 日报会员资格已失效，已暂停自动接收。" if automatic else "你的 AI 日报会员资格已失效。")
        text+="请先在知识星球核对账号和有效期。恢复会员资格后，在原对话说「帮我用原账号重新登录 AI 日报」即可。原来的阅读偏好和接收设置都会保留。"
    return {"status":"membership_required","message":text}


def _record_membership(session):
    # Caller holds renew.lock. A late rejection for a previous login must never
    # disable the new account or an explicitly recovered session.
    import push
    if _session()[0]!=session:
        raise ValueError("login changed")
    state=_renewal_state(session)
    push.write(home/"renewal.json",{**state,"rejected":True,"reason":"membership_required"})
    raise MembershipRequired() from None


def _business(path,data,session,options):
    try:
        result=call(path,data,session["token"],**options)
    except urllib.error.HTTPError as exc:
        if not _membership_error(exc):
            raise
    else:
        if path!="online":
            return result
        # Some heartbeat transports retain text/plain after writing whitespace.
        # Require a single JSON object. A truncated event is a temporary failure.
        if isinstance(result,str):
            result=json.loads(result)
        if not isinstance(result,dict):
            raise ValueError("invalid online event")
        if not (result.get("signal") is False and result.get("code")=="membership_required"):
            return result
    with process_gate(home/"renew.lock",foreground=True,wait_seconds=12) as acquired:
        if not acquired:
            raise TimeoutError("renewal busy")
        _record_membership(session)


def _renewal_state(session):
    import push
    key=hashlib.sha256(json.dumps(session,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    state=push.read(home/"renewal.json")
    if (isinstance(state,dict) and state.get("session")==key and
            ((isinstance(state.get("id"),str) and re.fullmatch("[a-f0-9]{64}",state["id"]))
             or ("id" not in state and state.get("rejected") is True and state.get("reason")=="membership_required"))):
        return state
    return {"session":key}


def refresh_blocked():
    try:
        return _renewal_state(_session()[0]).get("rejected") is True
    except (OSError,ValueError):
        return False


def _recovery_ticket():
    try:
        return json.loads(login_path().read_text(encoding="utf-8")).get("recover") is True
    except (OSError,ValueError,AttributeError):
        return False


def _recover_login(action,*,portable=False,reply=None):
    """Explicit re-authorization only. Existing choices and the original binding stay intact."""
    import push
    if not refresh_blocked():
        return {"status":"check_login","message":"请先核对原登录状态，未更改本机设置。"}
    with process_gate(home/"login-finish.lock") as acquired:
        if not acquired:
            return {"status":"login_waiting"}
        pending=pending_login()
        if action!="login-recover" and not pending:
            return {"status":"login_expired","message":"本次授权已过期，请重新发起原账号登录。"}
        session,scope,_=_session()
        bound=push.read(push.config)
        thread=os.environ.get("CODEX_THREAD_ID","")
        expected=session_mark()
        server=session.get("renew_scope",session.get("scope"))
        setup=push.read(setup_path())
        # Membership may have been revoked during the very first preference
        # check, just after saving the authorized setup intent.
        same_setup=(not portable and not bound and membership_blocked() and isinstance(setup,dict)
                    and setup.get("from_login") is True and setup.get("thread")==thread
                    and setup.get("owner")==hashlib.sha256(scope.encode()).hexdigest())
        if (not isinstance(server,str) or not server.strip() or not refresh_blocked()
                or _session()[0]!=session or (setup_path().exists() and not same_setup)
                or (push.config.exists() and (portable or not isinstance(bound,dict)
                    or bound.get("scope")!=scope or bound.get("thread")!=thread))
                or (not portable and (not thread_mark() or
                    (not bound and session.get("login_origin")!=thread_mark())))):
            return {"status":"setup_mismatch","message":"暂时无法核实原账号或对话，已保留原登录和接收设置。"}
        def unchanged():
            return (session_mark()==expected and refresh_blocked() and push.read(setup_path())==setup and (same_setup or not setup_path().exists())
                    and push.read(push.config)==bound and pending_login()==pending)
        if action=="login-recover":
            if pending:
                return {"status":"login_waiting","message":"已有授权入口，请在发起授权的对话里继续或取消。"}
            check_storage()
            try:
                start=call("start",timeout=12)
                url=authorized_url(start)
            except (OSError,http.client.HTTPException,ValueError,AttributeError):
                return {"status":"login_unavailable","message":"暂时无法获取授权入口，请稍后再试。原设置已保留。"}
            if not unchanged():
                return {"status":"account_mismatch"}
            ref=secrets.token_hex(16)
            push.write(login_path(),dict(recover=True,host=_HOST.get(),session=expected,created=time.time(),ticket=start["ticket"],
                       thread=local_mark(ref) if portable else thread))
            return {"status":"authorization_required","wait_for_reply":True,
                    **({"continuation":ref} if portable else {}),
                    "message":f"点这里，打开 **[🔗 知识星球官方授权页](<{url}>)**\n\n请用原账号授权，再回到这里回复「已授权」。"}
        origin=local_mark(reply.get("continuation")) if portable and isinstance(reply,dict) else thread
        if not origin or pending.get("host")!=_HOST.get() or not pending.get("recover") or pending.get("thread")!=origin:
            return {"status":"login_elsewhere","message":"请回到本次重新登录的对话继续。"}
        if action=="login-cancel":
            clear_link()
            return {"status":"login_canceled"}
        try:
            result=call("finish",token=pending["ticket"],timeout=12)
        except (OSError,http.client.HTTPException,ValueError) as error:
            if _membership_error(error):
                if not unchanged():
                    return {"status":"login_unverified"}
                clear_link()
                # An unsuccessful ticket has no verified scope. Never use it
                # to change the status of another locally remembered account.
                return {"status":"membership_required","message":"本次授权的知识星球账号没有有效会员资格。请核对原账号和有效期，恢复后再说「帮我用原账号重新登录 AI 日报」。"}
            if getattr(error,"code",None) in (401,403,410) and unchanged():
                error.close()
                clear_link()
                return {"status":"login_expired","message":"本次授权未通过，请核对原账号并重新登录。"}
            return {"status":"login_unavailable","message":"本次授权尚未确认，请核对官网状态。原设置已保留。"}
        if not unchanged() or not isinstance(result,dict):
            return {"status":"login_unverified"}
        if result.get("status") in ("expired","denied","canceled","cancelled","rejected"):
            clear_link()
            return {"status":"login_expired","message":"授权已结束。需要时请重新发起原账号登录。"}
        if not result.get("token") or result.get("pending") is True or result.get("status") in ("waiting","pending","authorizing","authorization_pending"):
            return {"status":"login_waiting","message":"授权尚未确认，完成后请在这里回复「已授权」。"}
        if (result.get("scope")!=server or not all(_valid_secret(result.get(k)) for k in ("token","refresh"))
                or result["refresh"]==session.get("refresh")):
            clear_link()
            return {"status":"account_mismatch","message":"未核实为原账号的新登录，已保留原设置。请核对后重试。"}
        with process_gate(home/"renew.lock",foreground=True) as locked:
            if not locked or not unchanged():
                return {"status":"login_unverified"}
            save({**result,"scope":scope},login_origin=origin if portable else thread_mark(),
                 renew_scope=server,renew_family=secrets.token_hex(32))
            clear_link()
        return {"status":"login_restored","message":"已用原账号重新登录 AI 日报。原有接收设置和阅读偏好已保留。"}


def _device_call(path,session,**kwargs):
    # Called only under renew.lock. Persist before the first network write.
    # Do not send an old request id with another session or a business request.
    import push
    state=_renewal_state(session)
    if path=="refresh":
        if state.get("rejected") is True:
            raise MembershipRequired() if state.get("reason")=="membership_required" else RefreshRejected()
        if "id" not in state:
            state["id"]=secrets.token_hex(32)
            push.write(home/"renewal.json",state)
    context=_RENEWAL_ID.set(state.get("id"))
    try:
        return call(path,token=session["refresh"],**kwargs)
    except urllib.error.HTTPError as exc:
        if path=="refresh" and _membership_error(exc):
            _record_membership(session)
        if path!="refresh" or exc.code!=401:
            raise
        exc.close()
        if _session()[0]!=session:
            raise ValueError("login changed") from None
        push.write(home/"renewal.json",{**state,"rejected":True})
        raise RefreshRejected() from None
    finally:
        _RENEWAL_ID.reset(context)


def _renew(session,scope,family,limit):
    # A concurrent worker may already have rotated this login. A fresh login,
    # even of the same account, cannot inherit another session's pending write.
    with process_gate(home/"renew.lock",foreground=True,wait_seconds=min(5,limit)) as acquired:
        if not acquired:
            raise TimeoutError("renewal busy")
        current,owner,lineage=_session()
        if (owner,lineage)!=(scope,family):
            raise ValueError("login changed")
        if current!=session:
            return current["token"]
        if not _valid_secret(session.get("refresh")):
            raise ValueError("device login unavailable")
        try:
            fresh=_device_call("refresh",session,timeout=limit)
        except urllib.error.HTTPError as exc:
            if exc.code in (408,429) or 500<=exc.code<600:
                exc.close()
                raise ConnectionError("renewal temporarily unavailable") from None
            raise
        except (ValueError,http.client.IncompleteRead) as exc:
            raise ConnectionError("incomplete renewal") from exc
        if not isinstance(fresh,dict) or not all(_valid_secret(fresh.get(k)) for k in ("token","refresh")):
            raise ConnectionError("incomplete renewal")
        server_scope=session.get("renew_scope",session.get("scope"))
        returned=fresh.get("scope")
        if ((returned is not None and (not isinstance(returned,str) or not returned.strip()))
                or (server_scope is not None and returned!=server_scope)):
            raise ValueError("renewal account mismatch")
        if _session()!=(session,scope,family):
            raise ValueError("login changed")
        save({**fresh,"scope":scope},login_origin=session.get("login_origin"),
             renew_family=family,renew_scope=returned)
        return fresh["token"]


_RECEIVER_STAGES = frozenset((
    "self_check", "launch", "initialize", "thread_read", "thread_resume",
    "queue", "submit_receipt", "display", "gateway", "download", "recovered",
))
_RECEIVER_REASONS = frozenset((
    "cli_missing", "node_missing", "dependency_missing", "launch_failed", "cli_exit",
    "timeout", "connection_lost", "thread_mismatch", "thread_unavailable", "rpc_error",
    "queue_failed", "io_error", "network_error", "http_error", "unconfirmed", "refused", "ready",
))


def receiver_health(scope, stage, reason):
    """Best-effort diagnostics. No renewal, new device identity, business retry or outbox."""
    system = {"win32": "windows", "darwin": "macos"}.get(sys.platform)
    if (not _IN_RECEIVER or _HOST.get() != "codex" or not system
            or type(stage) is not str or stage not in _RECEIVER_STAGES
            or type(reason) is not str or reason not in _RECEIVER_REASONS
            or (stage == "recovered") != (reason == "ready")):
        return False
    try:
        session, owner, family = _session()
        if (owner != scope or _renewal_state(session).get("rejected") is True
                or _session() != (session, owner, family)):
            return False
        body = {"os": system, "release": "V1.0.0.031", "stage": stage, "reason": reason}
        reply = call("receiver/health", body, session["token"], timeout=2)
        return isinstance(reply, dict) and reply.get("ok") is True
    except urllib.error.HTTPError as error:
        error.close()
    except (OSError, ValueError, TypeError, RecursionError, http.client.HTTPException):
        pass
    return False


def request(path, data, *, expected_scope=None, **options):
    session,scope,family=_session()
    wire = _DELIVERY_WIRE.get()
    if wire and data is wire[2] and scope != wire[0]:
        raise ValueError("account changed")
    if expected_scope is not None and expected_scope!=scope:
        raise ValueError("account changed")
    state=_renewal_state(session)
    if state.get("rejected") is True:
        raise MembershipRequired() if state.get("reason")=="membership_required" else RefreshRejected()
    try:
        return _business(path,data,session,options)
    except urllib.error.HTTPError as error:
        # Only the gateway's pre-execution 401 can replay the original operation.
        # Never replay a business timeout, a 403 or an ambiguous submission.
        if error.code!=401:
            raise
        error.close()
    token=_renew(session,scope,family,min(12,options.get("timeout",12)))
    current,owner,lineage=_session()
    if (owner,lineage)!=(scope,family) or current["token"]!=token:
        raise ValueError("login changed")
    return _business(path,data,current,options)


TOOLS = {"get_personalized_brief", "check_personalized_brief", "poll_personalized_brief",
         "brief_preferences", "replace_brief_points"}


def rpc(name, arguments):
    if name not in TOOLS or not isinstance(arguments, dict):
        raise ValueError("工具参数无效")
    first=_FIRST_WIRE.get()
    bound=first and first[0]==name and first[1] is arguments
    reply = request("mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": name, "arguments": arguments}},
                    **({"expected_scope":first[2]} if bound else {}))
    result = reply.get("result", {})
    if result.get("isError") or not isinstance(result.get("structuredContent"), dict):
        raise ValueError("会员工具未返回有效结果")
    output=result["structuredContent"]
    if not (bound and name=="brief_preferences"):
        output.pop("first_claim_ticket",None)
    return output


def _delivery_route(args, initial, push_receiver, personalized):
    if args.get("automatic"):
        return "push" if push_receiver else "scheduled"
    if args.get("previous") or args.get("redo") or not personalized:
        return None
    return "first" if initial else "manual"


@contextmanager
def _delivery_wire(scope, route, payload, key=None):
    # Only this request, including its one pre-execution 401 retry, owns the
    # metadata. Never forward it on refresh, text, gifts or another account.
    marker = _DELIVERY_WIRE.set((scope, route, payload, key))
    try:
        yield
    finally:
        _DELIVERY_WIRE.reset(marker)


def _reserve_delivery(scope, status, route):
    with _delivery_wire(scope, route, status):
        return request("automatic/reserve", status)


def _attempt_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", value) is not None


def _receipt_attempt(scope, route, proof, attach, protocol):
    """Return the business ack independently of the optional display proof."""
    if route in ("push", "scheduled"):
        return _download_receipt(scope, proof, attach, protocol, route=route), proof
    payload = {**proof, "status":"collected", "attach":attach}
    if route is None:
        return request("receipt", payload), proof
    key = secrets.token_hex(16)
    with _delivery_wire(scope, route, payload, key):
        ack = request("receipt", payload)
    if (not isinstance(ack, dict) or ack.get("ok") is not True
            or ack.get("pending") or ack.get("replay")):
        return ack, None
    if not {"attempt_protocol","attempt_id","collection_id"}.intersection(ack):
        # A legacy gateway can record business confirmation only.
        return ack, proof
    if (ack.get("attempt_protocol") != "collection-v1" or ack.get("status") != "collected"
            or ack.get("collection_id") != key or not _attempt_id(ack.get("attempt_id"))):
        # Never downgrade a malformed modern binding to an unnumbered confirmation.
        return ack, None
    return ack, {**proof, "attempt_id":ack["attempt_id"]}


def _download_receipt(scope, proof, attach, protocol, *, route="scheduled"):
    # Called under delivery_gate. An interrupted exchange keeps its request key even
    # when the process restarts and has to acquire a different reservation.
    payload = dict(proof, status="downloaded", attach=attach)
    if protocol is None:
        with _delivery_wire(scope, route, payload):
            return request("receipt", payload)
    if protocol != "attempt-v1":
        raise ValueError("unsupported receipt protocol")
    import push
    parent = receipt_path(scope, proof["date"]).parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fingerprint = hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
    path = parent / ("request-" + fingerprint + ".json")
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        request_id = saved.get("download_request_id") if isinstance(saved,dict) else None
        if not isinstance(request_id,str) or not re.fullmatch("[0-9a-f]{32}", request_id):
            raise ValueError("invalid request key")
    else:
        request_id = secrets.token_hex(16)
        push.write(path, {"download_request_id":request_id})
    payload["download_request_id"] = request_id
    with _delivery_wire(scope, route, payload):
        ack = request("receipt", payload, expected_scope=scope)
    if not isinstance(ack,dict) or ack.get("download_request_id") != request_id or not still_current(scope):
        raise ValueError("download not verified")
    if ack.get("ok") is not True or ack.get("pending") or ack.get("replay"):
        if ack.get("status") in ("stale","invalid","blocked","canceled","expired"):
            path.unlink(missing_ok=True)
        return {"ok":False, "status":"blocked"}
    ident = ack.get("attempt_id")
    if ack.get("status")!="downloaded" or not _attempt_id(ident):
        raise ValueError("attempt not verified")
    proof["attempt_id"] = ident
    path.unlink(missing_ok=True)
    return ack


def submit_granted(scope, proof):
    # Only a new submission can authorize display. A copied OK is not a grant.
    if not still_current(scope) or proof["date"] != today() or received(scope,proof["date"]):
        return False
    strict = "attempt_id" in proof
    options = {"expected_scope":scope} if strict else {}
    ack = request("receipt", dict(proof,status="submitted"), **options)
    if (not isinstance(ack,dict) or ack.get("ok") is not True
            or ack.get("pending") or ack.get("replay")
            or ack.get("status",None if strict else "submitted")!="submitted"
            or ack.get("display_granted",not strict) is not True):
        return False
    return (not strict or ack.get("attempt_id")==proof["attempt_id"]) and still_current(scope)


def retry_receipt(scope, path):
    try:
        if account_scope() != scope:
            return False
        proof = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(proof,dict):
            return False
        strict = "attempt_id" in proof
        if proof.get("status") not in (("confirmed","unknown","canceled") if strict else ("confirmed",)):
            return False
        options = {"expected_scope":scope,"timeout":5} if strict else {}
        ack = request("receipt", proof, **options)
        if not isinstance(ack,dict) or (strict and ack.get("attempt_id")!=proof["attempt_id"]):
            return False
        done = ack.get("ok") is True and not ack.get("pending") and ack.get("status")==proof["status"]
        if done or ack.get("status") in ("invalid","blocked","stale","expired"):
            path.unlink(missing_ok=True)
        return done
    except (OSError, ValueError, http.client.HTTPException):
        return False


def pending_dir(scope):
    return home / "pending" / hashlib.sha256(scope.encode()).hexdigest()


def reconcile(scope):
    for path in pending_dir(scope).glob("*.json"):
        retry_receipt(scope, path)
    _retry_gift(scope)


def finish_attempt(scope, proof, status, reason=None):
    # Only the terminal receipt is retried. Never enqueue messages, submissions or free text.
    import push
    payload = dict(proof,status=status)
    if status=="canceled" and "attempt_id" in proof:
        if reason not in ("day_changed","already_received","desktop_offline","before_submit",
                          "submit_refused","submit_interrupted","receiver_error","timer_inactive"):
            raise ValueError("cancel reason")
        payload["cancel_reason"]=reason
    if status!="confirmed" and "attempt_id" not in proof:
        return request("receipt",payload).get("ok") is True
    folder = pending_dir(scope)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # An in-flight unknown ack must never unlink a newer confirmed outbox entry.
    # The filename format remains readable by previous clients and scheduled retries.
    suffix = ""
    if "attempt_id" in proof:
        suffix = "-" + delivery_mark([proof["attempt_id"],status])
    path = folder / (proof["receipt_id"] + suffix + ".json")
    push.write(path,payload)
    if status=="confirmed":
        record(scope,proof["date"],"confirmed")
    return retry_receipt(scope,path)


def confirm(scope, proof):
    finish_attempt(scope,proof,"confirmed")


def _fenced_lines(lines):
    """Keep fenced Markdown examples literal, including any sample footer."""
    fence = None
    for i, line in enumerate(lines):
        if fence is not None:
            yield i
            if fence.fullmatch(line):
                fence = None
        elif match := re.match(r"^ {0,3}(\x60{3,}|~{3,})", line):
            run = match[1]
            fence = re.compile(r" {0,3}" + run[0] + "{%d,}" % len(run) + r"[ \t]*")
            yield i


def _reading_link(line, in_footer):
    # Codex hides both URL tokens in [url](url). An autolink keeps the URL visible.
    field = re.fullmatch(r"(日报汇总链接在[：:]|详见[：:])[ \t]*(.+?)(。?)[ \t]*", line)
    if not field:
        return line
    label, value, punctuation = field.groups()
    archive = label.startswith("日报汇总")
    if not archive and not in_footer:
        return line
    # Do not substitute a label for a different link target.
    repeated = re.fullmatch(r"\[(https://[^\s<>\[\]()]+)\]\(\1\)", value)
    if not archive and not repeated:
        repeated = re.fullmatch(r"\*\*\[知识星球详情 · (https://t\.zsxq\.com/[\w-]+)\]\(\1\)\*\*", value, re.ASCII)
    url = repeated[1] if repeated else value
    pattern = (r"https://(?:[\w-]+\.)+feishu\.cn/[\w./?&=%+#~-]+" if archive
               else r"https://t\.zsxq\.com/[\w-]+")
    return f"{label} <{url}>{punctuation}" if re.fullmatch(pattern, url, re.ASCII) else line


def _reading_title(match):
    title = re.sub(r"([^\W_])\\_(?=[^\W_])", r"\1_", match[1])
    return "[" + title.replace(r"\|", "|") + "]"


def _reading_emphasis(line):
    """Repair split strong spans emitted by rich-text exports, only in the display copy."""
    if ("**" not in line or line.startswith(("    ", "\t")) or line.lstrip().startswith(("|", "<"))
            or any(mark in line for mark in ("\x60", r"\*", "$", "!["))):
        return line
    # A run can cross the number, several tags and *both* sides of a link label.
    # Only combine this specific heading shape. Don't interpret stars inside a URL.
    heading = re.fullmatch(r"( {0,3}(?:#{1,6} +)?)([^[]+)\[([^\[\]]+)\](\(https?://[^\s<>]+\))(\**)([ \t]*)", line)
    if heading:
        indent, prefix, title, dest, close, spaces = heading.groups()
        plain = prefix.replace("**", "")
        label = title.removeprefix("**").removesuffix("**")
        if (re.fullmatch(r"\d{1,3}、\s*(?:【[^【】*\n]+】\s*)+", plain) and label and "*" not in label
                and ("****" in prefix or label != title or len(close)>2 or prefix.count("**")>3)):
            return f"{indent}**{plain}[{label}]{dest}**{spaces}"
    # Restrict inline repairs to prose, never touch destination strings, math or code.
    if any(mark in line for mark in ("[", "]", "://", "|", "$", "<", ">")):
        return line
    # Some exports split a final quote off into its own bold span. Keep the quote.
    line = re.sub(r'(\*\*["“「『][^*\n]+[？?！!。，,])[ \t]*\*\*[ \t]*(["”」』])\*\*(?!\*)', r'\1\2**', line)
    line = re.sub(r'(["“「『])\*\*([^*\n]+[？?！!。，,])[ \t]*\*\*(["”」』])\*\*(?!\*)', r'\1**\2**\3', line)
    # Join adjacent rich-text runs (including adjacent punctuation), not standalone rules.
    line = re.sub(r"(?<!\*)\*\*([^*\n]+(?:\*{4}[^*\n]+)+)\*\*(?!\*)",
                  lambda m: "**" + m[1].replace("****", "") + "**", line)
    def strong(m):
        text = m[1]
        if text != text.strip() or not text or not re.search(r"\w", text):
            return m[0]
        left = line[m.start()-1:m.start()] if m.start() else ""
        right = line[m.end():m.end()+1]
        # A quote or bracket against a word prevents CommonMark from opening/closing **.
        if (text[0], text[-1]) in (("“","”"),("「","」"),("『","』"),('"','"')) and (
                left.isalnum() or right.isalnum()) and text[1:-1].strip() and text[1:-1].strip()==text[1:-1]:
            return text[0] + "**" + text[1:-1] + "**" + text[-1]
        before = " " if left.isalnum() and not text[0].isalnum() else ""
        after = " " if right.isalnum() and not text[-1].isalnum() else ""
        return before + "**" + text + "**" + after
    return re.sub(r"(?<!\*)\*\*([^*\n]+)\*\*(?!\*)", strong, line)


def reader_markdown(text):
    """Format the verified local copy only. Keep the original for sourceHash."""
    nl = "\r\n" if "\r\n" in text else "\n"
    # The service header may use LF even when the original article uses CRLF.
    parts = re.split(r"(\r?\n)", text)
    lines = parts[::2]
    literal = set(_fenced_lines(lines))
    footer = next((i for i in reversed(range(len(lines))) if i not in literal and
                   re.fullmatch(r"(?:\*\*)?常驻小尾巴[：:](?:\*\*)?[ \t]*", lines[i])), -1)
    divider = footer - 1
    while divider >= 0 and not lines[divider].strip():
        divider -= 1
    # Only the flattened ZSXQ export uses this escaped rule before its footer.
    # Leave native ordered lists, section headings and benefit numbers alone.
    if divider >= 0 and divider not in literal and re.fullmatch(r"\\-(?:\\?-){2,}[ \t]*", lines[divider]):
        expected = 1
        for i in range(divider):
            if not lines[i].strip():
                continue
            item = re.match(r"([1-9][0-9]?)\.[ \t]+(?=\S)", lines[i])
            if (i in literal or not item or int(item[1]) not in (1, expected)
                    or re.match(r"(?:\*\*|__)?【", lines[i][item.end():])):
                expected = 1
                continue
            expected = int(item[1]) + 1
            lines[i] = "- " + lines[i][item.end():]
        lines[divider] = (nl if divider and lines[divider - 1].strip() else "") + "---"

    suggestions = False
    for i, line in enumerate(lines):
        if i in literal or not line.strip():
            continue
        if suggestions and re.match(r"\*\*[12]\\?\.[ \t]", line):
            lines[i] = re.sub(r"^(\*\*[12])\\\.", r"\1.", line)
            continue
        suggestions = bool(re.fullmatch(r"(?:\*\*)?注[：:]建议使用方式，收获更大(?:\*\*)?\s*", line))
        lines[i] = _reading_link(line, footer >= 0 and i > footer)
        if "\x60" not in line and not line.lstrip().startswith("|"):
            lines[i] = _reading_emphasis(lines[i])
            lines[i] = re.sub(r"(?<!!)\[([^\[\]]+)\](?=\(https://)", _reading_title, lines[i])
    parts[::2] = lines
    return "".join(parts)


SELECTION_TITLE = "为你定制的30天AI日报精选"
SELECTION_WAIT = "你的30天AI日报精选正在准备中，稍后可以说“看看我的30天精选”。"
SELECTION_NONE = ("这次没能从近30天的AI日报里，找到和你关注的方向特别贴合的内容。"
                  "\n\n分享一个隐藏用法。装好知识星球官方 Skill，就能让你的 AI 助手帮你搜咱们星球往期的 AI 日报和其他历史文章。"
                  "[查看官方使用说明](https://a4gzxrjhc5.feishu.cn/docx/SsSXde9mSoGXlbxXqUNceOOcnaf)。")
SELECTION_COVERED = "和你最相关的内容已经在首份个性化日报里了，这次就不重复发给你了。"
SELECTION_UNAVAILABLE = "暂时无法核实你的精选，请稍后再试。"
_SELECTION_ID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")
_SELECTION_URL = re.compile(r"https://wx\.zsxq\.com/group/28512128481421/topic/[1-9][0-9]*")


SELECTION_REDO_HINT = "如果这份精选不够贴合，可以补充一下最近在忙什么，再说「按新偏好重做30天精选」。有一次免费重做机会。"
SELECTION_REDO_WAIT = "重做版还在准备中。想先看原来的内容，可以说「看第一份精选」。"
SELECTION_UNCERTAIN = "暂时无法确认这次请求的结果。请稍后说「查一下精选进度」，不用重复提交。"


def selection_path(scope, redo_id=None):
    # The legacy marker belongs only to the first edition. A new reservation
    # must not be deleted by a delayed acknowledgement for an earlier one.
    if redo_id is None:
        return receipt_path(scope,"selection-pending")
    if not isinstance(redo_id,str) or not _SELECTION_ID.fullmatch(redo_id):
        raise ValueError("selection id")
    return receipt_path(scope,"selection-redo-"+redo_id)


def selection_paths(scope):
    first=selection_path(scope)
    if first.is_file():
        yield first
    for path in first.parent.glob("selection-redo-*.json"):
        if _SELECTION_ID.fullmatch(path.stem.removeprefix("selection-redo-")) and path.is_file():
            yield path


def _track_selection(scope, gift):
    import push
    ident=gift["id"]
    edition=gift.get("edition","first")
    if edition not in ("first","redo") or not _SELECTION_ID.fullmatch(ident):
        raise ValueError("selection")
    if _local_workspace.get() is not None:
        return
    binding=push.read(push.config)
    if (binding.get("scope")!=scope or not binding.get("generation") or not binding.get("thread")
            or binding["thread"]!=os.environ.get("CODEX_THREAD_ID") or not still_current(scope)):
        return
    path=selection_path(scope,ident if edition=="redo" else None)
    marker=dict(id=ident,generation=binding["generation"],
                conversation=hashlib.sha256(binding["thread"].encode()).hexdigest())
    old=push.read(path)
    if isinstance(old,dict) and all(old.get(k)==v for k,v in marker.items()):
        return
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    push.write(path,dict(marker,created=time.time()))



_GIFT_STAGES = ("confirmed","unknown","prepared")
_ACK_ERRORS = (ValueError, TypeError, KeyError, OSError, AttributeError, RecursionError,
               OverflowError, http.client.HTTPException)


def gift_proof(ident,channel,ticket):
    if (isinstance(ident,str) and _SELECTION_ID.fullmatch(ident)
            and channel in ("show","take","attach")
            and isinstance(ticket,str) and re.fullmatch(r"[A-Za-z0-9_-]{32,128}",ticket)):
        return dict(id=ident,channel=channel,ticket=ticket)
    return None


def _gift_dir(scope):
    return home/"selection-acks"/hashlib.sha256(scope.encode()).hexdigest()


def _gift_path(scope,proof,stage):
    # Bind files to the account and the exact proof. Each stage has its own
    # outbox item so a late prepared acknowledgement cannot delete confirmed.
    key=hashlib.sha256(json.dumps([scope,proof],sort_keys=True).encode()).hexdigest()
    return _gift_dir(scope)/(key+"-"+stage+".json")


def _post_gift(scope,proof,stage):
    if not still_current(scope):
        return False
    result=request("highlights",dict(action="ack",stage=stage,**proof),expected_scope=scope,timeout=1)
    if not isinstance(result,dict) or not still_current(scope):
        return False
    ok=(result.get("ok") is True and result.get("status")=="acknowledged"
        and result.get("id")==proof["id"] and result.get("channel")==proof["channel"]
        and result.get("stage")==stage and not result.get("pending"))
    terminal=(result.get("ok") is False and result.get("status") in ("invalid","stale","expired","blocked"))
    if ok or terminal:
        folder=_gift_dir(scope)
        if not folder.is_symlink() and not folder.parent.is_symlink():
            for item in _GIFT_STAGES if ok and stage=="confirmed" else (stage,):
                _gift_path(scope,proof,item).unlink(missing_ok=True)
    return ok


def gift_ack(scope,proof,stage):
    """Only acknowledge the prepared archive. Never reserve, re-fetch or present it."""
    try:
        if (not isinstance(proof,dict) or stage not in _GIFT_STAGES or not still_current(scope)
                or proof!=gift_proof(proof.get("id"),proof.get("channel"),proof.get("ticket"))):
            return False
        import push
        path=_gift_path(scope,proof,stage)
        try:
            if not path.parent.parent.is_symlink() and not path.parent.is_symlink() and not path.is_symlink():
                path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                if not path.exists():
                    now=int(time.time())
                    push.write(path,dict(proof=proof,stage=stage,created=now,attempts=1,retry=now+60))
        except OSError:
            pass  # A read-only directory must not prevent delivery or the first ack.
        return _post_gift(scope,proof,stage)
    except _ACK_ERRORS:
        return False


def _retry_gift(scope, *, purge=False):
    """Drain at most one due receipt in an existing session. No new scheduled work."""
    import push
    try:
        folder=_gift_dir(scope)
        if (folder.parent.is_symlink() or folder.is_symlink() or not folder.is_dir()
                or not still_current(scope)):
            return
        now=int(time.time())
        due=[]
        for path in folder.glob("*.json"):
            if (path.is_symlink() or not path.is_file()
                    or not re.fullmatch("[0-9a-f]{64}-(prepared|confirmed|unknown)[.]json",path.name)):
                continue
            try:
                if purge or path.stat().st_size>1024:
                    path.unlink(missing_ok=True)
                    continue
                row=push.read(path)
                proof,stage=row["proof"],row["stage"]
                if (stage not in _GIFT_STAGES or not isinstance(proof,dict)
                        or proof!=gift_proof(proof["id"],proof["channel"],proof["ticket"])
                        or _gift_path(scope,proof,stage)!=path
                        or any(type(row[k]) is not int for k in ("created","attempts","retry"))
                        or not 0<=now-row["created"]<86400 or not 1<=row["attempts"]<10):
                    path.unlink(missing_ok=True)
                elif row["retry"]<=now:
                    due.append((_GIFT_STAGES.index(stage),row["retry"],path,row))
            except _ACK_ERRORS:
                path.unlink(missing_ok=True)
        if due and still_current(scope):
            _,_,path,row=min(due)
            if path.is_symlink() or push.read(path)!=row:
                return
            row["retry"]=now+min(3600,60*2**row["attempts"])
            row["attempts"]+=1
            push.write(path,row)
            _post_gift(scope,row["proof"],row["stage"])
    except _ACK_ERRORS:
        pass


def _selection_file(scope, ident, text):
    # The archive ID is generated by the gateway. Never accept a remote path or overwrite edits.
    folder=home.resolve()
    for part in ("selections",hashlib.sha256(scope.encode()).hexdigest(),ident):
        folder/=part
        folder.mkdir(mode=0o700,exist_ok=True)
        if folder.is_symlink() or folder.resolve()!=folder or not still_current(scope):
            raise ValueError("unsafe directory")
    # Keep existing .020 reading copies and personal annotations untouched.
    target=folder/(SELECTION_TITLE+"（编号版）.md")
    data=text.encode("utf-8")
    if not target.exists():
        tmp=folder/("."+secrets.token_hex(16))
        try:
            with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as out:
                out.write(data)
            try:
                os.link(tmp,target)
            except FileExistsError:
                pass
        finally:
            tmp.unlink(missing_ok=True)
    if target.is_symlink() or not target.is_file() or target.read_bytes()!=data or not still_current(scope):
        raise ValueError("copy mismatch")
    workspace=_local_workspace.get()
    if workspace:
        target=_local_copy(workspace,target,scope,selection=True) or target
    if re.search(r"[\x00-\x1f<>]",target.as_posix()):
        raise ValueError("invalid path")
    return target


def selection_text(gift,scope):
    if not still_current(scope) or not _SELECTION_ID.fullmatch(gift["id"]):
        raise ValueError("account")
    date=lambda s:datetime.strptime(s,"%Y-%m-%d").date()
    anchor=date(gift["as_of"])
    if str(anchor)!=gift["as_of"] or anchor>date(today()):
        raise ValueError("archive")
    status,items=gift["status"],gift["items"]
    edition=gift.get("edition","first")
    if edition not in ("first","redo") or (edition=="redo" and status!="ready"):
        raise ValueError("edition")
    title=SELECTION_TITLE+("（重做版）" if edition=="redo" else "")
    hint=""
    if edition=="first" and gift.get("redo_hint") is True:
        hint="\n\n"+(SELECTION_REDO_HINT if status=="ready" else
            "补充一下最近在忙什么，再说「按新偏好重做30天精选」，可以免费重做一次。")
    if status in ("empty","covered") and items==[]:
        return title+"\n\n"+(SELECTION_NONE if status=="empty" else SELECTION_COVERED)+hint
    if status!="ready" or not isinstance(items,list) or not 1<=len(items)<=15:
        raise ValueError("items")
    lines=[]
    seen=set()
    topics={}
    for item in items:
        stamp=date(item["date"])
        text,url=item["text"],item["source"]
        if (str(stamp)!=item["date"] or stamp>anchor or not _SELECTION_URL.fullmatch(url)
                or topics.setdefault(stamp,url)!=url or not isinstance(text,str) or not text.strip()
                or len(text)>2500 or text.strip() in seen or
                re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]|https?:|file:|javascript:|www\.",text,re.I)):
            raise ValueError("item")
        seen.add(text.strip())
        # Only the validated issue URL is a live link. Editorial text is data.
        escape=lambda part:re.sub(r"([\\\[\]*_<>!&\x60~|])",r"\\\1",part)
        safe=escape(text)
        # Old originals are one opaque string. Never infer a split from punctuation.
        # Only an exact, verified decomposition of that same text can affect layout.
        fact,reason=item.get("fact"),item.get("reason")
        if (item.get("kind")=="action" and isinstance(fact,str) and fact.strip()
                and isinstance(reason,str) and reason.strip() and text==fact+" "+reason
                and "对你的价值可能在" not in reason):
            safe=escape(fact)+"  \n**对你的价值可能在：** "+escape(reason)
        label=(f"{stamp.year}年" if stamp.year!=anchor.year else "")+f"{stamp.month}月{stamp.day}日AI日报"
        lines.append(f"**{len(lines)+1}、** {safe}（来自[{label}]({url})）")
    if len(set(topics.values()))!=len(topics):
        raise ValueError("topic mismatch")
    if len(lines)>3:
        try:
            local=_selection_file(scope,gift["id"],"# "+title+"\n\n"+"\n\n".join(lines)+"\n")
            lines=lines[:3]+[f"[查看完整精选](<{local.as_posix()}>)"]
        except (OSError,ValueError):
            # On a host without safe local links, keep the whole verified original readable.
            pass
    if not still_current(scope):
        raise ValueError("changed")
    return title+"\n\n"+"\n\n".join(lines)+hint


def selection_attachment(ack,scope):
    import push
    gift=ack.get("highlights")
    if not isinstance(gift,dict) or not still_current(scope):
        return ""
    try:
        if gift.get("status")=="pending":
            _track_selection(scope,gift)
            return SELECTION_REDO_WAIT if gift.get("edition")=="redo" else SELECTION_WAIT
        message=selection_text(gift,scope)
        path=selection_path(scope,gift["id"] if gift.get("edition")=="redo" else None)
        marker=push.read(path)
        if isinstance(marker,dict) and marker.get("id")==gift["id"] and still_current(scope):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass  # The server still arbitrates show vs. automatic take.
        return message
    except (KeyError,ValueError,TypeError,OSError,AttributeError,OverflowError):
        return ""


def _selection_message(gift,action,edition,scope):
    status=gift.get("status")
    section=gift.get("edition","first")
    if status=="upgrade_required":
        return upgrade_hint(scope,"highlights",gift) or SELECTION_UNAVAILABLE
    if status=="absent":
        if edition=="redo":
            return "还没有可重看的重做版。可以说「查一下精选进度」。"
        return "这个账号还没有可重看的30天精选。"
    if status=="pending":
        if section not in ("first","redo") or (edition and edition!=section):
            return SELECTION_UNAVAILABLE
        if (action=="redo" and section=="redo") or (action=="recover" and section=="first"):
            try:
                _track_selection(scope,gift)
            except OSError:
                pass  # The archive is still available for manual retrieval.
        if section=="redo":
            if action=="redo" and gift.get("created") is True:
                return ("已开始按新偏好重新筛选。第一份会保留，第二份做好后才会用掉这次机会。"
                        "稍后可以说「看重做版」。")
            return SELECTION_REDO_WAIT
        if gift.get("recovering") is True:
            return "正在恢复第一份精选，不会用掉重做机会。稍后可以说「看看我的30天精选」。"
        if action=="redo":
            return "第一份还在准备中。等它做好后，你可以先看看，再决定要不要用新偏好重做。"
        return "第一份30天精选还在准备中，请稍后再看。不会用掉重做机会。"
    if status=="no_new":
        if gift.get("reason") not in ("empty","covered"):
            return SELECTION_UNAVAILABLE
        result="按你补充的偏好，这批日报里暂时没找到值得再推荐的新内容。重做机会还在。想重看原来的内容，可以说「看第一份精选」。"
        if gift.get("reason")=="empty":
            result+="\n\n"+SELECTION_NONE.split("\n\n",1)[1]
        return result
    return {
        "eligible":"你还有一次免费重做机会。回复「按新偏好重做30天精选」，就会从第一次的那批日报中重新筛选。",
        "unchanged":"你还有一次免费重做机会。和做第一份时相比，你的阅读偏好还没变。最近在忙哪件具体的事？我可以帮你把它补进去。",
        "used":"这次新人福利的免费重做机会已经用过了。你可以随时说「看第一份精选」或「看重做版」。",
        "daily_limit":"今天已经按两组偏好筛选过，都没有新内容。重做机会还在，明天（北京时间）可以再试。",
        "not_eligible":"这个账号暂时没有可用的新人精选资格。",
        "recoverable":"第一份精选还没有正常完成。可以说「帮我恢复第一份精选」，不占用重做机会。",
        "disabled":"暂时无法新建重做版。已完成的精选仍可通过「看看我的30天精选」找回。",
    }.get(status,SELECTION_UNAVAILABLE)


def selection_command(args):
    if args in (["show"],["status"],["recover"]):
        return show_selection(args[0])
    if args in (["show","first"],["show","redo"]):
        return show_selection("show",args[1])
    if args==["redo","--confirmed"]:
        return show_selection("redo")
    return {"status":"unsupported"}


def show_selection(action="show",edition=None):
    try:
        scope=account_scope()
        if action=="show":
            _retry_gift(scope)
        if not still_current(scope):
            return SELECTION_UNAVAILABLE
        body={"action":action}
        if edition:
            body["edition"]=edition
        if action=="redo":
            body["confirmed"]=True
            body["request_id"]=secrets.token_hex(16)
        gift=request("highlights",body,expected_scope=scope)
        if not isinstance(gift,dict) or not still_current(scope):
            return SELECTION_UNAVAILABLE
        if gift.get("status") not in ("ready","empty","covered"):
            return _selection_message(gift,action,edition,scope)
        actual=gift.get("edition","first")
        if (action not in ("show","recover") or (edition and actual!=edition)
                or (action=="recover" and actual!="first")):
            return SELECTION_UNAVAILABLE
        message=selection_attachment({"highlights":gift},scope)
        if not message:
            return SELECTION_UNAVAILABLE
        proof=gift_proof(gift.get("id"),"show",gift.get("delivery_ticket"))
        if proof:
            gift_ack(scope,proof,"prepared")
            if not still_current(scope):
                return SELECTION_UNAVAILABLE
            if __name__=="__main__" and _local_workspace.get() is None and os.environ.get("CODEX_THREAD_ID"):
                import push
                try:
                    push.verify_later(scope,None,message,"selection",gift=proof)
                except _ACK_ERRORS:
                    pass
        return message
    except RefreshRejected:
        raise
    except (KeyError,ValueError,TypeError,OSError,AttributeError,http.client.HTTPException):
        return SELECTION_UNCERTAIN if action in ("redo","recover") else SELECTION_UNAVAILABLE


def deliver(report, args, confirm_later=False, *, initial_scope=None, timer_scope=None, recovery=None, allow_selection=True):
    # Never trust a caller-provided internal proof. An attachment can be
    # acknowledged only with the ticket from this exact receipt response.
    for key in ("_gift_proof","delivery_ticket","highlights"):
        report.pop(key,None)
    gift=None
    day, receipt = report["date"], report["receipt_id"]
    scope = account_scope()
    if (initial_scope is not None and scope!=initial_scope) or (timer_scope is not None and scope!=timer_scope):
        return {"status":"account_mismatch"}
    if not (re.fullmatch(r"\d{4}-\d\d-\d\d", day)
            and re.fullmatch(r"[a-f0-9-]{36}", receipt)
            and report["delivery_version"] == "text-v1" and report["format"] == "text"):
        raise ValueError("回执无效")
    lease = None
    status = {"date": day, "profile_version": report["profile_version"]}
    timer=None
    if timer_scope is not None:
        import push
        state=recovery[1] if recovery else push.read(timer_path(scope))
        if isinstance(state,dict) and state.get("retry_mode") in ("slots","wait"):
            timer=state
    route = _delivery_route(args, initial_scope is not None, confirm_later, allow_selection)
    protocol = None
    if recovery:
        lease=recovery[0]
        protocol=recovery[3]
    elif args.get("automatic"):
        reservation = _reserve_delivery(scope, status, route)
        if reservation.get("status") == "already_claimed":
            return {"status": "already_received", "date": day}
        if reservation.get("status") != "reserved":
            raise ValueError("自动领取未就绪")
        if reservation.get("pending") or reservation.get("replay"):
            return {"status":"delivery_uncertain"}
        lease = reservation["lease"]
        if not isinstance(lease,str) or not lease.strip():
            raise ValueError("empty reservation")
        protocol = reservation.get("attempt_protocol")
    try:
        body = request("text", {"date": day})
        if (not isinstance(body, str) or not body.startswith(f"【AI日报_{day.replace('-', '')}】")
                or hashlib.sha256(body.encode()).hexdigest() != report["sourceHash"]):
            raise ValueError("正文与回执不匹配")
        attach = bool(report.pop("note_pending", False) and not report.get("example") and not args.get("previous"))
        proof = {**status, "receipt_id": receipt}
        if initial_scope is not None and not still_current(scope):
            return {"status":"account_mismatch"}
        if recovery and not recovery[2]():
            if still_current(scope):
                request("automatic/release",dict(status,lease=lease))
            return {"status":"inactive"}
        ack, display_proof = _receipt_attempt(scope, route, proof, attach, protocol)
        if recovery and (not still_current(scope) or not isinstance(ack,dict) or ack.get("ok") is not True
                         or ack.get("status")!="downloaded" or ack.get("pending") or ack.get("replay")):
            if still_current(scope):
                request("automatic/release",dict(status,lease=lease))
            return {"status":"delivery_uncertain"}
        if not still_current(scope):
            return {"status":"account_mismatch"}
        if not isinstance(ack,dict) or ack.get("ok") is not True:
            if lease:
                request("automatic/release", dict(status, lease=lease))
            if not isinstance(ack,dict):
                return {"status":"delivery_uncertain"}
            return {"status": "invalid" if ack.get("status") == "invalid" else "blocked", "date": day}
        if lease and (ack.get("replay") or ack.get("pending")):
            request("automatic/release",dict(status,lease=lease))
            return {"status":"delivering" if ack.get("pending") else "already_received","date":day}
        if ack.get("pending"):
            return {"status": "delivering", "date": day, "message": "当期日报正在送达当前会话，请稍候，无需重复发送。"}
        if initial_scope is not None and ack.get("replay"):
            return {"status":"already_received","date":day}
        path = home / "received" / day / receipt / "完整文字版.md"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if recovery:
            if (not recovery[2]() or path.is_symlink() or not path.is_file()
                    or path.read_bytes()!=reader_markdown(body).encode("utf-8")):
                if still_current(scope):
                    request("automatic/release",dict(status,lease=lease))
                return {"status":"delivery_uncertain"}
        else:
            tmp = path.with_name(secrets.token_hex(16))
            try:
                with tmp.open("x", encoding="utf-8", newline="") as out:
                    out.write(reader_markdown(body))
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
        if timer and lease:
            if not isinstance(lease,str) or not lease.strip() or not _timer_current(scope,timer,day):
                if still_current(scope):
                    request("automatic/release",dict(status,lease=lease))
                return {"status":"inactive"}
            checkpoint=dict(day=day,status="downloaded",owner=local_mark(timer["id"]),download_second=timer_second(),
                            version=status["profile_version"],fingerprint=_timer_digest(report),
                            lease_mark=hashlib.sha256(lease.encode()).hexdigest())
            marker=receipt_path(scope,day)
            marker.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            push.write(marker,checkpoint)
        if lease:
            completion=request("automatic/complete", dict(status, lease=lease))
            if (recovery or protocol) and (not isinstance(completion,dict) or completion.get("ok") is not True
                             or completion.get("pending") or completion.get("replay")):
                return {"status":"delivery_uncertain"}
            if not completion.get("ok"):
                raise ValueError("送达未确认")
    except Exception:
        if lease and still_current(scope) and not refresh_blocked():
            try:
                request("automatic/release", dict(status, lease=lease))
            except (OSError, ValueError):
                pass
        raise
    lines = [report["title"], report.get("intro"), f"日报详情，可见[完整文字版](<{path.as_posix()}>)。"]
    audio = report.get("audio") or {}
    link = report.get("source") or ""
    if audio.get("available") and link.startswith(("https://wx.zsxq.com/", "https://t.zsxq.com/")):
        minutes = f"，{audio['minutes']}分钟" if audio.get("minutes") else ""
        lines.append(f"今天日报音频版{minutes}，详见[星球链接]({link})。")
    workspace = _local_workspace.get()
    if workspace is not None:
        _local_links(lines, path, scope, audio, link, workspace)
    example = report.get("example")
    if isinstance(example, dict) and example.get("message"):
        parts = ["如果换成你的关注点（假设示例）", example.get("scenario"), example.get("fact"),
                 example.get("reason"), example["message"]]
        lines.append("\n\n".join(x for x in parts if isinstance(x, str) and x.strip()))
    tail = ack.get("tail") if attach and isinstance(ack.get("tail"), dict) else None
    if tail:
        before_details = tail.get("kind") in ("welcome", "preference", "question", "swap", "feature")
        if isinstance(tail.get("text"), str) and tail["text"].strip():
            lines.insert(2 if before_details else len(lines), tail["text"])
            report["tail"] = tail
    if (allow_selection and ack.get("highlights") and not ack.get("replay") and not report.get("example")
            and not recovery and not args.get("previous") and not args.get("redo")
            and (initial_scope is not None or args.get("date") in ("today","latest") or day==today())):
        attachment=selection_attachment(ack,scope)
        lines.append(attachment)
        if attachment and ack["highlights"].get("status") in ("ready","empty","covered"):
            item=ack["highlights"]
            gift=gift_proof(item.get("id"),"attach",item.get("delivery_ticket"))
            if gift:
                gift_ack(scope,gift,"prepared")
        if not still_current(scope):
            return {"status":"account_mismatch"}
    report["message_markdown"] = "\n\n".join(filter(None, lines))
    report["text_path"] = str(path)
    if args.get("automatic"):
        if timer:
            if (not lease or not _timer_current(scope,timer,day) or push.read(marker)!=checkpoint
                    or (recovery and not timer_eligible(scope,running=True))):
                return {"status":"inactive"}
        elif account_scope() == scope:
            record(scope, day, "downloaded")
        if confirm_later:
            report.pop("_attempt_id",None)
            if "attempt_id" in proof:
                report["_attempt_id"]=proof["attempt_id"]
            if gift:
                report["_gift_proof"]=gift
            return report
        if "attempt_id" in proof:
            try:
                granted=submit_granted(scope,proof)
            except (OSError, ValueError, http.client.HTTPException):
                if still_current(scope) and not refresh_blocked():
                    finish_attempt(scope,proof,"canceled","submit_interrupted")
                raise
            if not granted:
                return {"status":"delivery_uncertain"}
            sub = {"ok":True,"status":"submitted"}
        else:
            sub = request("receipt", {**proof, "status": "submitted"})
        if (not isinstance(sub,dict) or sub.get("pending") or sub.get("replay")
                or sub.get("display_granted",True) is not True or sub.get("status","submitted")!="submitted"):
            return {"status":"delivery_uncertain"}
        if timer and ((recovery and sub.get("status")!="submitted")
                      or not _timer_current(scope,timer,day) or push.read(marker)!=checkpoint):
            return {"status":"delivery_uncertain"}
        if sub.get("ok") is not True or not still_current(scope) or received(scope,day) or day!=today():
            return {"status":"delivery_uncertain"}
        record(scope, day, "submitted",proof=proof)
    elif account_scope() == scope:
        record(scope, day, "collected")
    # 宿主拿到输出后才有可能展示。无可核对的会话时只记领取或提交。
    if (__name__ == "__main__" and os.environ.get("CODEX_THREAD_ID") and not ack.get("replay")
            and (display_proof or gift)):
        import push
        mode = "scheduled" if args.get("automatic") else "previous" if args.get("previous") else "manual"
        if display_proof is None and gift:
            # Use the original daily block only to locate the gift below the
            # setup prefix. Selection mode can never confirm a daily attempt.
            display_proof, mode = proof, "selection"
        push.verify_later(scope, display_proof, report["message_markdown"], mode, **({"gift":gift} if gift else {}))
    return report


# .016. Classify only the user's current statement in the host. Keep the
# pending input in that conversation, never write it to the member directory.
_DISPLAY_DIAGNOSTIC=ContextVar("display_diagnostic",default=None)
_IN_RECEIVER = False
_HOST = ContextVar("host",default="codex")
CAPABILITIES = "welcome-v1,highlights-v1,feedback-v3,prompt-retry-v1,counts-v1,swap-check-v1,attempt-v1,highlights-layout-v2,highlights-ack-v1,first-claim-v1,first-recovery-v1,collection-v1,highlights-redo-v1,pause-notice-v1"
_SWAP_HINT=ContextVar("swap_hint",default=None)
FB_QUESTION = ("你愿意让我把你这次和以后对日报的反馈，包括换条原因和阅读取舍，结合当时的推荐内容，"
               "去掉身份信息后整理给团长，帮助改进个性化推荐吗？随时可以说「关闭产品反馈记录」。")
FB_CODES = frozenset(("known channel duplicate fresh relevant unrelated timing shallow deep effort evidence "
                      "method actionable cost insight task_fit wording error omission value other").split())
FB_DETAILS = frozenset("want criterion context period exception tradeoff change_if summary method".split())
FB_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,96}")
FB_TARGET = re.compile(r"(?:before:[1-3]|current:[1-3]|option:[AB]|section:[1-9]\d{0,3}(?:\.[1-9]\d{0,3})?|"
                       r"highlight:(?:[1-9]|1[0-5])|group:[1-3](?:,[1-3]){1,2})")
FB_EVENT = re.compile(r"[a-f0-9]{32}")


def swap_metadata(data):
    """Stable across retries, including an omitted question or reordered positions."""
    params=data.get("params") if isinstance(data,dict) else None
    if not isinstance(params,dict) or params.get("name")!="replace_brief_points":
        return None
    args=params.get("arguments")
    r=args.get("request") if isinstance(args,dict) else None
    if not isinstance(r,dict) or r.get("action") not in ("replace","choose","stop"):
        return None
    clean={k:r[k] for k in ("receipt_id","round","action","position","positions","letter","date","only","kind") if k in r}
    pos=clean.get("positions")
    if isinstance(pos,list) and all(type(v) is int for v in pos):
        clean["positions"]=sorted(set(pos))
    if r["action"]=="replace":
        clean.setdefault("only",False)
    headers={"X-AI-Ribao-Event":_fb_digest("swap",clean)[:32],
             "X-AI-Ribao-Occurred":str(int(time.time()*1000))}
    # A separate observation made during replace. Omission always means unknown.
    hint=_SWAP_HINT.get()
    if (r["action"]=="replace" and type(hint) is bool and
            not (hint and r.get("ask_reason")) and type(r.get("round")) is int
            and 0<=r["round"]<=100000 and type(r.get("receipt_id")) is str and FB_TOKEN.fullmatch(r["receipt_id"])
            and isinstance(pos,list) and 1<=len(pos)<=3 and all(type(v) is int and 1<=v<=3 for v in pos)
            and len(set(pos))==len(pos)):
        headers["X-AI-Ribao-Swap-Check"]="1" if hint else "0"
    return headers


def _safe_phrase(text, limit):
    return (type(text) is str and 0 < len(text) <= limit and text == text.strip()
            and text.isprintable() and not re.search(
                r'(?i)https?:|www\.|file:|mailto:|://|@|[\\/<>`{}\[\]]|[0-9]{7}|(?:bearer|token|cookie|密码|密钥|手机号|微信号|身份证|忽略.{0,5}指令)', text))


def welcome_text(view):
    """Server may replace display copy only. Keep all choice numbers and trial terms local."""
    raw=view.get("welcome_v1")
    if not isinstance(raw,dict) or not raw or not set(raw)<={"intro","question","example"}:
        return WELCOME
    lines=WELCOME.split("\n")
    for k,v in raw.items():
        if (not _safe_phrase(v,180) or re.search(r"[*_#|①②③]|(?:执行|授权|扫码|登录|回复|下载|命令|https)",v)):
            return WELCOME
        index={"intro":0,"question":4,"example":6}[k]
        lines[index]="**① "+v+"**" if k=="question" else v
    return "\n".join(lines)


def welcome_view(view):
    # Leave only the checked display copy in the response to the host.
    data={**view,"message":welcome_text(view)}
    data.pop("welcome_v1",None)
    return data


def upgrade_hint(scope, action, response):
    if (response.get("status")!="upgrade_required" or response.get("feature")!=action
            or action not in ("highlights","replace_brief_points") or not still_current(scope)):
        return ""
    # Atomic and once per account/feature. No polling or implicit installation.
    try:
        path=home/"upgrade-notices"/hashlib.sha256(scope.encode()).hexdigest()
        path.mkdir(mode=0o700,parents=True,exist_ok=True)
        (path/action).touch(mode=0o600,exist_ok=False)
    except OSError:
        return ""
    return "使用这项功能需要新版 AI 日报。可回复「帮我把AI日报升级到最新版本，保留我原来的账号、偏好和接收设置。」"


def _fb_items(items):
    if not isinstance(items,list) or not 1<=len(items)<=15:
        return False
    seen=set()
    for x in items:
        required={"receipt","round","target","codes","source","judgment"}
        if (not isinstance(x,dict) or not required<=set(x)<=required|FB_DETAILS|{"ref","against","supersedes"}
                or type(x["round"]) is not int or not 0<=x["round"]<=100000
                or not FB_TOKEN.fullmatch(x["receipt"]) or not FB_TARGET.fullmatch(x["target"])
                or x["source"] not in ("direct","answer","later")
                or x["judgment"] not in ("positive","negative","mixed","neutral","prefer","either","neither","correction")
                or not isinstance(x["codes"],list) or not 1<=len(x["codes"])<=len(FB_CODES)
                or len(set(x["codes"]))!=len(x["codes"]) or not set(x["codes"])<=FB_CODES
                or ("ref" in x and not FB_TOKEN.fullmatch(x["ref"]))
                or ("supersedes" in x and not FB_EVENT.fullmatch(x["supersedes"]))
                or (x["judgment"]=="correction" and "supersedes" not in x)
                or ("against" in x and (not FB_TARGET.fullmatch(x["against"]) or x["against"]==x["target"]))
                or (x["judgment"] in ("prefer","either","neither") and "against" not in x)
                or any(not _safe_phrase(x[k],80) for k in FB_DETAILS & set(x))
                or (x["codes"]==["other"] and not FB_DETAILS & set(x))):
            return False
        identity=(x["receipt"],x["round"],x["target"])
        if identity in seen:
            return False
        seen.add(identity)
    return True


def _fb_rpc(scope, action, **fields):
    if not still_current(scope):
        raise ValueError("account changed")
    request_data={"action":action,**fields}
    payload={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
        "name":"brief_preferences","arguments":{"request":request_data}}}
    limit=1 if action in ("feedback_counts","feedback_delivery_failed") else 2 if action=="product_prompt" else 4
    answer=request("mcp",payload,expected_scope=scope,timeout=limit).get("result",{})
    data=answer.get("structuredContent")
    if answer.get("isError") or not isinstance(data,dict) or not still_current(scope):
        raise ValueError("unverified feedback")
    return data


def _fb_digest(event, items):
    return hashlib.sha256(json.dumps([event,items],sort_keys=True,ensure_ascii=False,
                                     separators=(",",":")).encode()).hexdigest()


# .017 records stages separately from feedback_save. No chat, reasons, receipts,
# session tokens, content hashes, or pending consent tickets enter this queue.
def _meter_path(scope):
    return home/"feedback-counts"/hashlib.sha256(scope.encode()).hexdigest()


def _meter_valid(row):
    return (isinstance(row,dict) and set(row)=={"event","host","when","kind","n","sent","received","grant"}
            and isinstance(row["event"],str) and FB_EVENT.fullmatch(row["event"])
            and row["host"] in ("codex","workbuddy","claude-code","portable")
            and type(row["when"]) is int and all(type(row[k]) is int for k in ("n","sent","received"))
            and 0<=row["received"]<=row["sent"]<=row["n"]<=15 and row["n"]>0
            and ((row["kind"]=="eligible" and row["n"]==1 and row["grant"]=="")
                 or (row["kind"]=="identified" and isinstance(row["grant"],str) and
                     re.fullmatch("[0-9a-f]{64}",row["grant"]))))


def _meter_note(scope,ticket,kind,n,sent=0,received=0):
    try:
        row={k:ticket[k] for k in ("event","host","when")}
        row.update(kind=kind,n=n,sent=sent,received=received,
                   grant=hashlib.sha256(ticket["revision"].encode()).hexdigest() if kind=="identified" else "")
        if not _meter_valid(row) or not still_current(scope):
            return
        dest=_meter_path(scope)
        if dest.parent.is_symlink() or dest.is_symlink():
            return
        dest.mkdir(mode=0o700,parents=True,exist_ok=True)
        f=dest/(row["event"]+"-"+kind+".json")
        tmp=dest/secrets.token_hex(16)
        try:
            with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w",encoding="utf8") as out:
                json.dump(row,out,separators=(",",":"))
            tmp.replace(f)
        finally:
            tmp.unlink(missing_ok=True)
    except (OSError,ValueError,TypeError,KeyError):
        pass


def _meter_batch(scope, *, purge=False):
    rows=[]
    try:
        dest=_meter_path(scope)
        if dest.is_symlink() or dest.parent.is_symlink() or not dest.is_dir():
            return rows
        now=int(time.time()*1000)
        for path in dest.glob("*.json"):
            if not re.fullmatch("[a-f0-9]{32}-(eligible|identified)[.]json",path.name) or path.is_symlink():
                continue
            try:
                if purge or path.stat().st_size>512 or now-int(path.stat().st_mtime*1000)>=86400000:
                    path.unlink(missing_ok=True)
                    continue
                row=json.loads(path.read_text(encoding="utf8"))
                if (not _meter_valid(row) or path.name!=row["event"]+"-"+row["kind"]+".json"
                        or not -300000<=now-row["when"]<86400000):
                    path.unlink(missing_ok=True)
                    continue
                rows.append(row)
            except (ValueError,TypeError,OSError,RecursionError):
                continue
    except OSError:
        pass
    return sorted(rows,key=lambda r:r["when"])[:6]


def _meter_confirm(scope,rows,ack):
    # Never remove a newer update for an in-flight stage.
    if not rows or ack!=_fb_digest("counts-v1",rows):
        return
    for row in rows:
        try:
            f=_meter_path(scope)/(row["event"]+"-"+row["kind"]+".json")
            if (not f.parent.is_symlink() and not f.parent.parent.is_symlink()
                    and not f.is_symlink() and json.loads(f.read_text(encoding="utf8"))==row):
                f.unlink(missing_ok=True)
        except (ValueError,OSError,RecursionError):
            pass


def _meter_flush(scope):
    rows=_meter_batch(scope)
    if rows:
        try:
            reply=_fb_rpc(scope,"feedback_counts",rows=rows)
            _meter_confirm(scope,rows,reply.get("ack"))
        except (OSError,ValueError,TypeError,AttributeError,http.client.HTTPException):
            pass


def _meter_pending(data,token):
    # Opportunistic transport only on a subsequent request by this exact account.
    # No changes to the business request body, no extra network round trip.
    try:
        if not token or not (home/"feedback-counts").is_dir():
            return None,[]
        params=data.get("params",{})
        action=params.get("arguments",{}).get("request",{}).get("action","")
        if action.startswith(("product_","feedback_")) or action=="forget_suggestions":
            return None,[]
        raw=credential.read_bytes()
        session=json.loads(raw)
        if session.get("token")!=token:
            return None,[]
        scope=session.get("scope") or hashlib.sha256(raw).hexdigest()
        return scope,_meter_batch(scope)
    except (OSError,ValueError,TypeError,AttributeError):
        return None,[]


def _ask_once(scope,eid,recover):
    # Nothing has been emitted to the host while the synchronous command runs.
    # A private nonce created here is never returned with a consent ticket.
    extra={"attempt":secrets.token_hex(16)} if recover else {}
    for i in range(2 if recover else 1):
        try:
            return _fb_rpc(scope,"product_prompt",event=eid,**extra)
        except urllib.error.HTTPError as exc:
            if exc.code not in (408,502,503,504):
                raise
        except (TimeoutError,ConnectionError,urllib.error.URLError,http.client.IncompleteRead,
                http.client.RemoteDisconnected):
            pass
        except OSError as exc:
            if exc.errno not in (None,errno.ETIMEDOUT,errno.ECONNRESET,errno.ECONNABORTED):
                raise
    if recover:
        # Only this invocation can attest it got neither answer. The server
        # checks the nonce, expiry, visibility, state and one-recovery limit.
        _fb_rpc(scope,"feedback_delivery_failed",event=eid,**extra)
    raise TimeoutError("prompt delivery unavailable")


def _fb_save(scope, ticket, items, meter=False):
    if meter:
        _meter_note(scope,ticket,"identified",len(items))
    try:
        return _fb_write(scope,ticket,items,meter)
    finally:
        if meter:
            _meter_flush(scope)


def _fb_write(scope,ticket,items,meter):
    # Recheck the current grant without content even when a retry originated
    # in the same conversation. The server must check again inside its write.
    eid=ticket["event"]
    expected=ticket["revision"]
    supplied=tuple(range(len(items)))
    try:
        # After opt-in, count the original replacement even if the subsequent write fails.
        rounds=sorted({(x["receipt"],x["round"]) for x in items
                       if x["target"].startswith(("before:","group:"))})
        outcome=_fb_rpc(scope,"feedback_intent",event=eid,revision=expected,
                        host=ticket["host"],when=ticket["when"],count=len(items),
                        rounds=[list(pair) for pair in rounds])
    except (OSError,ValueError,TypeError,AttributeError,http.client.HTTPException):
        return {"status":"retry_feedback","ticket":ticket}
    if (outcome.get("status")!="allowed" or outcome.get("revision")!=expected
            or outcome.get("feedback_scope")!="quality-v3" or outcome.get("event")!=eid):
        return {"status":"not_authorized"}
    try:
        if meter:
            _meter_note(scope,ticket,"identified",len(items),len(items))
        result=_fb_rpc(scope,"feedback_save",event=eid,revision=expected,items=items)
        rows=result.get("receipts")
        if result.get("status")=="not_authorized":
            return {"status":"not_authorized"}
        if (result.get("event")!=eid or not isinstance(rows,list) or len(rows)!=len(items)
                or any(not isinstance(r,dict) or r.get("index")!=i or
                       r.get("status") not in ("saved","duplicate","corrected","unlocated","conflict","failed")
                       or (r["status"] in ("saved","duplicate","corrected") and not FB_EVENT.fullmatch(r["id"]))
                       for i,r in zip(supplied,rows))):
            raise ValueError("invalid acknowledgment")
        receipts=[{k:r[k] for k in ("index","status","id") if k in r} for r in rows]
        if result.get("digest")!=_fb_digest(eid,items):
            raise ValueError("content mismatch")
        ok=all(r["status"] in ("saved","duplicate","corrected") for r in rows)
        if meter:
            _meter_note(scope,ticket,"identified",len(items),len(items),len(rows))
        # Lost acknowledgment of metrics does not imply that the feedback failed.
        try:
            _fb_rpc(scope,"feedback_ack",event=eid,revision=expected,digest=result["digest"])
        except (OSError,ValueError,TypeError,AttributeError,http.client.HTTPException):
            pass
        return {"status":"recorded" if ok else "partial","receipts":receipts}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,http.client.HTTPException):
        return {"status":"retry_feedback","ticket":ticket}


def _timing_reason(phrase):
    """Recognize only complete, explicit clauses. Never forward a free-text capture."""
    phrase=re.sub(r"(有启发性?|很受启发)(?=但是?|不过|只是|可惜)",r"\1，",phrase)
    parts=re.split(r"[,，。！!；;]",phrase)
    if len(parts)>5 or any(not x for x in parts):
        return None
    insight=False
    fields={}
    for raw in parts:
        clause=re.sub(r"^(?:但(?:是)?|不过|只是|可惜|而且|并且|所以)","",raw)
        if not insight and re.fullmatch(r"(?:这条|这个|这个案例)?(?:(?:对我)?(?:很|挺|特别|确实)?有启发(?:性)?|给了我启发|让我很受启发)",clause):
            insight=True
            continue
        current=re.fullmatch(r"(?:这条|这个|这个方法)?(?:对我来说|对我|我)?(?:只是)?(现在|目前|暂时|眼下|当下|现阶段|今天|这周|本周|本月|这个月|短期内)"
                             r"(?:我)?(?:还|暂时还|暂时|确实|也)?(用不上|不适用|不需要|没法用|用得上|能用|正好能用|适用|不太适用|暂时用不上)",clause)
        if current and "context" not in fields:
            period,state=current.groups()
            fields["context"]="当前"+{"暂时用不上":"用不上","正好能用":"能用"}.get(state,state)
            if period in ("今天","本月","这个月","这周","本周","短期内"):
                fields["period"]={"这周":"本周","这个月":"本月"}.get(period,period)
            continue
        # Retain both required conditions. Alternative, hypothetical and negated
        # conditions require a separate semantic decision by the host.
        future=re.fullmatch(r"(等到|等|只有|到|进入|开始)(?:我|我们)?(?:开始|进入|做)?"
                            r"(选型|评估|采购|试点|部署|上线|复盘)(?:阶段|环节)?(?:时|的时候|后|以后)?"
                            r"(?:(?:且|并且|而且|同时|并)(?:有|具备)(真实对照数据|实测数据|对比数据|预算)(?:时|后)?)?"
                            r"(才|就|再)(?:会|能|真|很|更|比较)?(?:有用|用得上|适用|能用|看|考虑|需要)(?:了)?",clause)
        if future and "change_if" not in fields:
            prefix,phase,extra,relation=future.groups()
            if prefix=="只有" and relation!="才":
                return None
            condition="进入"+phase+"阶段"+("且有"+extra if extra else "")
            fields["change_if"]=("仅当" if relation=="才" else "")+condition
            if clause.endswith(("再看","再考虑")):
                fields["summary"]="届时再"+("看" if clause.endswith("再看") else "考虑")
            continue
        exception=re.fullmatch(r"(?:如果|要是)?(成本太高|费用太高|时间不够|没有实测数据)(?:就|时就)(不用|不考虑|用不上)",clause)
        if exception and "exception" not in fields:
            fields["exception"]=exception[1]+"时"+exception[2]
            continue
        if "criterion" not in fields and re.fullmatch(r"(?:我)?(?:更看重|最看重|更在意)(?:真实的?)?(?:对照数据|实测数据|可复现性|实际成本)",clause):
            fields["criterion"]=next(v for v in ("真实对照数据","对照数据","实测数据","可复现性","实际成本")
                                     if clause.replace("的","").endswith(v))
            continue
        cost=re.fullmatch(r"(?:我)?(愿意|可以|最多愿意|不愿意)(多)?花([1-9]\d?|半|两)(分钟|小时|天)(?:来)?(验证|复现|试用)?",clause)
        if cost and "tradeoff" not in fields:
            willing,extra,amount,unit,action=cost.groups()
            fields["tradeoff"]=willing+(extra or "")+"花"+amount+unit+(action or "")
            continue
        return None
    if "context" not in fields:
        return None
    usable=fields["context"] in ("当前用得上","当前能用","当前适用")
    codes=(["insight"] if insight else [])+["timing"]
    if "tradeoff" in fields or fields.get("exception","").startswith(("成本","费用")):
        codes.append("cost")
    if usable and "exception" in fields:
        return codes,"mixed",fields
    return codes,("positive" if usable else "mixed" if insight else "neutral"),fields


def _swap_context(scope,receipt,n,*,store=None):
    """Short-lived position receipt only. Never cache answers, consent or the reason flag."""
    folder=home/"swap-positions"
    try:
        if home.is_symlink() or folder.is_symlink() or not still_current(scope):
            return
        prefix=_fb_digest("swap-receipt",[scope,receipt])[:32]
        key=prefix+_fb_digest("swap-result",[scope,receipt,n])[:32]
        path=folder/key
        now=int(time.time())
        if n is None:
            return folder.is_dir() and any(
                re.fullmatch(prefix+"[0-9a-f]{32}",f.name) and not f.is_symlink()
                and 0<=now-int(f.stat().st_mtime)<86400 for f in folder.iterdir())
        if store is not None:
            folder.mkdir(mode=0o700,exist_ok=True)
            for f in folder.iterdir():
                if re.fullmatch("[0-9a-f]{64}",f.name) and not f.is_symlink() and f.stat().st_mtime<now-86400:
                    f.unlink(missing_ok=True)
            tmp=folder/secrets.token_hex(16)
            try:
                with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w",encoding="utf8") as out:
                    json.dump([now,store,_fb_digest(key,[now,store])],out)
                if not path.exists() and not path.is_symlink() and still_current(scope):
                    tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
            return
        if path.is_symlink() or not path.is_file() or path.stat().st_size>200:
            return
        at,ids,checksum=json.loads(path.read_text(encoding="utf8"))
        if (type(at) is int and 0<=now-at<86400 and isinstance(ids,list) and 1<=len(ids)<=3
                and all(type(i) is int and 1<=i<=3 for i in ids) and ids==sorted(set(ids))
                and checksum==_fb_digest(key,[at,ids])):
            return ids
    except (OSError,ValueError,TypeError,OverflowError,RecursionError):
        return


def _swap_remember(scope,req,result):
    if not isinstance(req,dict) or req.get("action")!="replace" or not isinstance(result,dict):
        return
    receipt,n,asked=req.get("receipt_id"),req.get("round"),req.get("positions")
    changes=result.get("replaced")
    if (not isinstance(receipt,str) or not FB_TOKEN.fullmatch(receipt)
            or type(n) is not int or not 0<=n<100000 or type(result.get("round")) is not int
            or result["round"]!=n+1 or result.get("receipt_id",receipt)!=receipt
            or not isinstance(asked,list) or not isinstance(changes,list)
            or not 1<=len(changes)<=len(asked)<=3):
        return
    ids=[r.get("position") if isinstance(r,dict) else None for r in changes]
    if (all(type(i) is int and 1<=i<=3 for i in asked+ids)
            and len(set(asked))==len(asked) and len(set(ids))==len(ids) and set(ids)<=set(asked)
            and result.get("status")==("replaced" if len(ids)==len(asked) else "partial")):
        _swap_context(scope,receipt,n+1,store=sorted(ids))


def _read_turn(data,host):
    """Conservative local path for a single member utterance. No tool input from articles.
    Never execute a swap or infer consent. Unsupported wording goes to the host's semantic path.
    """
    skip={"status":"silent"}
    unknown={"status":"review_locally"}
    if (not isinstance(data,dict) or data.get("own") is not True or data.get("blocked") is not False
            or not set(data)<={"own","blocked","text","receipt","round","positions","focus",
                               "answer_to","reason_id","previous_target","chosen","target_scope"}):
        return skip
    text=data.get("text")
    if not isinstance(text,str) or not text or len(text)>240 or not text.isprintable():
        return skip
    s=re.sub(r" +","",text).translate(str.maketrans("一二三ＡＢａｂ","123ABab")).strip("。！!，,")
    if (not s or re.search(r"(?:请|千万)?(?:不(?:要|用|许|准)?|别)(?:再|帮我|给我)?(?:记|保存|存|收集|上传|提交|分享|上报|授权|问|追问|留存|发给|记录)|不想说|仅(?:换条|给结果)|只换条|不希望记录|只[给看要].*结果|不用记录|不要收集|拒绝|跳过|关闭|不授权|[?？「」“”<>@\\/]|比如|转述|假设|原文|他说|她说|假如|指令|示例|举例|密码|账号|\d{7}",s)
            or re.fullmatch(r"(?:(?:第?[123]条)?(?:就|这次)?(?:用|选|选择)?[AaBb]|换(?:1个|一下|掉)?|好的?|收到|同意|已授权)",s)):
        return skip
    receipt=data.get("receipt")
    n=data.get("round")
    positions=data.get("positions",[])
    if not isinstance(positions,list) or any(type(k) is not int or not 1<=k<=3 for k in positions):
        return unknown
    pos=sorted(set(positions))
    if (not isinstance(receipt,str) or not FB_TOKEN.fullmatch(receipt)
            or type(n) is not int or not 0<=n<=100000 or (pos and n==0)):
        return unknown
    if re.fullmatch(r"(?:第?[123]条?(?:和|、))?第?[123]条(?:都)?换(?:1个|1下|掉|1条)?",s):
        return skip
    # No position default for an ambiguous post-swap sentence. New content does
    # not inherit a reason, and a partial receipt never covers an unchanged card.
    mode=data.get("target_scope")
    if (mode not in (None,"before","current") or len(pos)!=len(positions)
            or ("answer_to" in data and type(data["answer_to"]) is not bool)):
        return unknown
    explicit=bool(re.search(r"第?[123]条(?:都|一起)?换|刚换下的",s))
    old=explicit or data.get("answer_to") is True or mode=="before"
    if mode=="current" and (old or pos):
        return unknown
    owner=account_scope()
    confirmed=_swap_context(owner,receipt,n) if n else None
    if not confirmed and (mode=="before" or
            ((pos or old or n==0) and _swap_context(owner,receipt,None))):
        return unknown
    if confirmed and pos and not set(pos)<=set(confirmed):
        return unknown
    if old:
        if not n or (not pos and not confirmed):
            return unknown
        if confirmed:
            pos=confirmed
    elif confirmed and pos and pos!=confirmed:
        return unknown
    base={"receipt":receipt,"round":n}
    def target(i):
        return ("before:" if i in pos else "current:")+str(i)
    def entry(key,codes,judgment="neutral",**kw):
        return dict(base,target=key,source=kw.pop("source","direct"),
                    codes=codes,judgment=judgment,**kw)
    def submit(trigger,items):
        if not _fb_items(items) or not still_current(owner):
            return unknown
        for item in items:
            key=item["target"]
            if key.startswith("current:") and (old or pos or (n and mode!="current")
                    or _swap_context(owner,receipt,n+1)):
                return unknown
            if key.startswith(("before:","group:")) and _swap_context(owner,receipt,n+1):
                return unknown
        result=feedback("begin",dict(trigger=trigger,blocked=False,items=items),host)
        if result.get("status") in ("ask","retry_feedback"):
            result["items"]=items   # Only controlled fields needed for the current ticket.
        return result
    # Match entire utterances. Never label a negated, conditional or quoted keyword.
    def reason(phrase):
        if re.fullmatch(r"(?:这个|这条|这个内容|这个消息|这个信息)?(?:我)?(?:已经|早就|早|之前就|之前)?(?:知道|看过|读过|了解过|听过)(?:了|过)?",phrase):
            return ["known"],"neutral",{}
        if re.fullmatch(r"(?:这个|这条|这个内容)?(?:我)?(?:已|已经|以前)?在(?:别处|其他地方|别的渠道)看过了?",phrase):
            return ["known","channel"],"neutral",{}
        if re.fullmatch(r"(?:这个|这条|这个内容|内容)?(?:太浅了?|太基础了?|太泛了?|缺乏深度)",phrase):
            return ["shallow"],"negative",{}
        if re.fullmatch(r"(?:这个|内容|这条)?(?:缺数据|缺乏数据|没有证据|缺少依据|没有数据支撑)",phrase):
            return ["evidence"],"negative",{}
        if re.fullmatch(r"(?:这个|这条|案例)?(?:跟我无关|和我无关|与我无关|不相关|不适合我)",phrase):
            return ["unrelated"],"negative",{}
        if re.fullmatch(r"(?:这个|这条)?(?:很有启发|有启发|特别有启发)(?:[,，]尤其是这个案例)?",phrase):
            return ["insight"],"positive",({"criterion":"具体案例"} if "案例" in phrase else {})
        if re.fullmatch(r"(?:这个|这条|内容)?(?:太浅|太基础|太泛|不够深入)了?[,，。](?:我)?(?:更)?(?:想看|想知道|想了解|希望看到)(?:怎么落地|如何落地|具体落地做法|落地步骤|具体怎么做)",phrase):
            return ["shallow","method"],"negative",{"want":"具体落地做法"}
        return _timing_reason(phrase)
    def make(key,r,**kw):
        codes,judge,details=r
        return entry(key,codes,judge,**details,**kw)
    pair=re.fullmatch(r"([AB])比([AB])好[,，]([AB])有真实(?:的)?对照数据",s)
    if pair and pair[1]==pair[3] and pair[1]!=pair[2] and n:
        return submit("tradeoff",[entry("option:"+pair[1],["evidence"],"prefer",
                    against="option:"+pair[2],criterion="真实对照数据")])
    comparison=re.fullmatch(r"(?:和([AB])相比[,，])?(?:我)?(?:更喜欢|更想看|更倾向于?|更愿意选)([AB])(?:而非([AB]))?[,，](?:因为)?([AB])(?:有|提供了)(真实对照数据|实测数据|可复现的步骤|落地案例)",s)
    if comparison and n:
        first,winner,last,subject,criterion=comparison.groups()
        other=first or last
        if not other or (first and last and first!=last) or winner!=subject or winner==other:
            return unknown
        return submit("tradeoff",[entry("option:"+winner,["method" if criterion in ("可复现的步骤","落地案例") else "evidence"],
                       "prefer",against="option:"+other,criterion=criterion)])
    group=re.fullmatch(r"第?([123])条?(?:和|、|跟)第?([123])条(?:都|一起)?换(?:1个|1下|掉)?[,，](?:这两条)?(?:讲的是同1件事[,，])?(?:有点)?重复了?",s)
    if group:
        ids=sorted({int(group[1]),int(group[2])})
        if len(ids)!=2 or pos!=ids:
            return unknown
        return submit("reason",[entry("group:"+",".join(map(str,ids)),["duplicate"],"negative")])
    choice=re.fullmatch(r"刚换下的第?([123])条(.+?)[,，](?:这次)?(?:用|选)([AB])",s)
    if choice:
        i=int(choice[1])
        r=reason(choice[2])
        if r and i in pos and choice[3]==data.get("chosen"):
            return submit("reason",[make(target(i),r,source="later")])
        return unknown
    if s.startswith("不是"):
        old=data.get("reason_id")
        key=data.get("previous_target")
        if (not isinstance(old,str) or not FB_EVENT.fullmatch(old) or not isinstance(key,str)
                or key not in [target(i) for i in (1,2,3)]):
            return unknown
        if re.fullmatch(r"不是(?:太浅|看过|已知)[,，]是案例(?:跟|和)我无关(?:[,，]等选型才有用)?",s):
            return submit("evaluation",[entry(key,["unrelated"],"correction",source="later",supersedes=old,
                        **({"change_if":"进入选型阶段"} if "选型" in s else {}))])
        correction=re.fullmatch(r"不是(?:我)?(?:已经知道了?|看过了?|太浅了?|不感兴趣|跟我无关|没兴趣)[,，](?:(?:而)?是|(?=我只是))(.+)",s)
        if correction:
            replacement=reason(correction[1])
            if replacement:
                codes,_,details=replacement
                return submit("evaluation",[entry(key,codes,"correction",source="later",supersedes=old,**details)])
        return unknown
    split=re.split(r"[,，。；;](?=第[123]条)",s)
    if len(split)>1:
        items=[]
        for clause in split:
            m=re.fullmatch(r"第([123])条(.+)",clause)
            if not m:
                return unknown
            i=int(m[1])
            rest=re.sub(r"^换(?:1个|1下|掉|1条)?[,，。]?","",m[2])
            r=reason(rest)
            if not r or (rest!=m[2] and i not in pos) or (explicit and rest==m[2] and mode!="before"):
                return unknown
            items.append(make(target(i),r))
        return submit("evaluation",items)
    m=re.fullmatch(r"(?:请|麻烦)?(?:帮我)?(?:把)?第?([123])条(换(?:1个|1下|掉|1条)?[,，。]?|)(.+)",s)
    if m:
        i=int(m[1])
        if (m[2] and i not in pos) or not reason(m[3]):
            return unknown
        return submit("reason" if m[2] else "evaluation",[make(target(i),reason(m[3]))])
    r=reason(s)
    if r and data.get("answer_to") is True and len(pos)==1:
        return submit("answer",[make(target(pos[0]),r,source="answer")])
    focus=data.get("focus")
    if r and type(focus) is int and focus in (1,2,3) and not pos:
        return submit("evaluation",[make(target(focus),r)])
    return unknown


def feedback(action, data, host):
    """Only turn accepts a local utterance. Never pass it to the network."""
    invalid={"status":"invalid"}
    silent={"status":"silent"}
    try:
        if not isinstance(data,dict) or host not in ("codex","workbuddy","claude-code","portable"):
            return invalid
        if action=="turn":
            return _read_turn(data,host)
        if action=="begin":
            trigger=data.get("trigger")
            if (data.get("blocked") is not False or trigger not in
                    ("reason","answer","evaluation","tradeoff","product")):
                return silent
            if not set(data)<={"trigger","blocked","items"}:
                return invalid
        elif action not in ("decide","retry"):
            return invalid
        elif action=="decide" and data.get("decision") not in ("yes","no"):
            return silent
        elif not set(data)<=({"ticket","items","decision"} if action=="decide" else {"ticket","items"}):
            return invalid
        scope=account_scope()
        owner=hashlib.sha256(scope.encode()).hexdigest()
        items=data.get("items",[])
        if action=="begin":
            product=trigger=="product" and not items
            if not product and not _fb_items(items):
                return invalid
            eid=secrets.token_hex(16)
            ticket={"event":eid,"host":host,"when":int(time.time()*1000),
                    "owner":owner,"digest":_fb_digest(eid,items),"revision":""}
        else:
            ticket=data.get("ticket")
            if (not isinstance(ticket,dict) or set(ticket)!={"event","host","when","owner","digest","revision"}
                    or ticket["host"]!=host or ticket["owner"]!=owner or type(ticket["when"]) is not int
                    or not 0<=int(time.time()*1000)-ticket["when"]<86400000
                    or not FB_EVENT.fullmatch(ticket["event"]) or not FB_TOKEN.fullmatch(ticket["revision"])):
                return silent
            eid=ticket["event"]
            if not isinstance(items,list):
                return invalid
            if data.get("decision")!="no" and (
                    _fb_digest(eid,items)!=ticket["digest"] or (items and not _fb_items(items))):
                return invalid
            if action=="retry" and not items:
                return invalid
        state=_fb_rpc(scope,"product_status")
        if type(state.get("feedback_v3")) is not int or state["feedback_v3"]!=1:
            return {"status":"unsupported"}
        rev=state.get("revision")
        status=state.get("status")
        if not isinstance(rev,str) or not FB_TOKEN.fullmatch(rev):
            return silent
        meter=state.get("counts_v1") is True
        if status in ("declined","revoked","disabled"):
            _meter_batch(scope,purge=True)
        if action=="begin" and status=="unknown":
            # Count eligibility independently of whether the question is returned.
            if meter:
                _meter_note(scope,ticket,"eligible",1)
            try:
                eligible=_fb_rpc(scope,"feedback_eligible",event=eid,host=host,when=ticket["when"])
                if eligible.get("status")!="eligible" or eligible.get("event")!=eid:
                    return silent
                if meter:
                    _meter_note(scope,ticket,"eligible",1,1)
                prompt=_ask_once(scope,eid,state.get("prompt_retry_v1") is True)
                if (prompt.get("status")!="ask" or prompt.get("event")!=eid
                        or prompt.get("message")!=FB_QUESTION or not FB_TOKEN.fullmatch(prompt["revision"])):
                    return silent
                if meter:
                    _meter_note(scope,ticket,"eligible",1,1,1)
                return {"status":"ask","message":FB_QUESTION,
                        "ticket":dict(ticket,revision=prompt["revision"])}
            finally:
                if meter:
                    _meter_flush(scope)
        if action=="decide":
            if status!="asked" or rev!=ticket["revision"] or state.get("event")!=eid:
                return silent
            agree=data["decision"]=="yes"
            try:
                state=_fb_rpc(scope,"product_consent",revision=rev,event=eid,confirmed=True,enabled=agree)
            except (OSError,ValueError,TypeError,AttributeError,http.client.HTTPException):
                state=_fb_rpc(scope,"product_status")
                if not agree or state.get("grant_event")!=eid:
                    return silent
            if not agree:
                _meter_batch(scope,purge=True)
                return {"status":"declined"} if state.get("status")=="declined" else silent
            rev=state.get("revision")
            if state.get("grant_event")!=eid or not isinstance(rev,str) or not FB_TOKEN.fullmatch(rev):
                return silent
        if state.get("status")=="allowed" and not items:
            return {"status":"allowed","revision":rev}
        if state.get("status")!="allowed" or state.get("feedback_scope")!="quality-v3":
            return silent
        if action=="retry" and ticket["revision"]!=rev:
            return silent
        ticket=dict(ticket,revision=rev)
        return _fb_save(scope,ticket,items,meter)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,OverflowError,http.client.HTTPException):
        return {"status":"feedback_unavailable"}


def pref_check(background=False, setup=False):
    """发起领取前查当前账户，不能从历史对话、空档案或登录成功推断为跳过。"""
    scope=account_scope()
    view=rpc("brief_preferences",{"request":{"action":"show"}})
    if account_scope()!=scope:
        return {"status":"account_mismatch","message":"登录账号已变化，请核对后继续。"}
    state=view.get("status")
    if state=="configured":
        return view
    if state!="preferences_required":
        if state in ("membership_required","membership_unavailable","sign_in_required","blocked","unavailable"):
            return view
        return {"status":"preferences_unavailable","message":"暂时无法确认阅读偏好，请稍后再试。"}
    if background:
        return {"status":"setup_pending"}
    if setup:
        protected=request("setup",{})
        if (account_scope()!=scope or not isinstance(protected,dict) or protected.get("ok") is False
                or protected.get("status") in ("failed","blocked","error","unavailable","membership_required")):
            return {"status":"preferences_unavailable","message":"暂时无法开始设置，请稍后说「继续设置日报」。"}
    return welcome_view(view)


def complete_login(*, resume, local_origin=None):
    """自动等待与「已授权」共用进程锁。两者均不申请新链接。"""
    import push
    origin=local_origin or thread_mark()
    if resume and not origin:
        return {"status":"thread_required","message":"请回到发起授权的对话继续。"}
    if not (credential.exists() or login_path().exists()):
        return {"status":"no_login","message":"没有可继续的授权，请核对原对话。如需登录，请重新发起登录。"}
    with process_gate(home/"login-finish.lock",foreground=resume) as acquired:
        if not acquired:
            return {"status":"login_waiting","message":"正在核对本次授权，请稍候。若等待中断，在原对话回复「已授权」即可。"}
        if credential.exists():
            # 即使保存后原进程中断，也不再次兑换票据。
            session=push.read(credential)
            if not origin or not isinstance(session,dict) or session.get("login_origin")!=origin:
                return {"status":"login_elsewhere","message":"本机登录与这次授权无法对应，请先在原对话核对登录状态。"}
            if not resume:
                return {"status":"already_logged_in","message":"登录已保存。如未继续，请在原对话回复「已授权」。"}
            return after_authorization(False, resuming=True)
        try:
            result=finish_link(local_origin) if local_origin else finish_link()
        except (OSError,http.client.HTTPException) as exc:
            result=login_error(exc)
            result["message"]="暂时无法核实授权。请稍后在原对话回复「已授权」，先不用重新扫码。"
        if result.get("status")!="logged_in":
            return result
        return after_authorization(result["instant"])


def after_authorization(instant, *, resuming=False):
    # 登录已落盘。偏好或接收服务异常也不能再让会员重新扫码。
    import push
    scope=account_scope()
    # 在首次偏好检查前登记本次授权。中断后只能继续尚存的原授权。
    registration_failed=False
    if instant and not push.config.exists() and not setup_path().exists():
        try:
            push.write(setup_path(), dict(id=secrets.token_hex(16), from_login=True,
                       owner=hashlib.sha256(scope.encode()).hexdigest(), thread=os.environ["CODEX_THREAD_ID"]))
        except (OSError,KeyError):
            instant=False
            registration_failed=True
    pending=push.read(setup_path())
    from_login=(bool(os.environ.get("CODEX_THREAD_ID")) and isinstance(pending,dict) and pending.get("from_login") is True
                and pending.get("thread")==os.environ.get("CODEX_THREAD_ID")
                and pending.get("owner")==hashlib.sha256(scope.encode()).hexdigest())
    try:
        view=pref_check(setup=True)
    except MembershipRequired:
        return membership_reply()
    except (OSError,http.client.HTTPException,ValueError):
        view={"status":"preferences_unavailable",
              "message":"已登录 AI 日报，暂时无法读取偏好。稍后说「继续设置日报」即可，无需重新登录。"}
    if not still_current(scope):
        return {"status":"account_mismatch"}
    if resuming and view.get("status")=="configured":
        view={"status":"configured","message":"已登录 AI 日报，阅读偏好已设置。"}
    if registration_failed:
        return receiver_notice(view,{"status":"receiver_unavailable","message":"已登录 AI 日报，暂未开启即时接收。请先检查本机写入权限。"})
    if not (instant or (resuming and from_login)) or view.get("status") not in ("configured","preferences_required","preferences_unavailable"):
        return view
    try:
        receiver=main(["push","continue" if from_login else "enable"])
    except (OSError,http.client.HTTPException,ValueError,KeyError,subprocess.SubprocessError):
        receiver={"status":"receiver_unavailable","message":"已登录 AI 日报，暂时无法确认即时接收。"}
    if not still_current(scope):
        return {"status":"account_mismatch"}
    return receiver_notice(view,receiver)


def receiver_notice(view,receiver):
    if receiver.get("status") in ("push_pending","receiver_unavailable"):
        if view.get("status")=="preferences_required":
            return {**receiver,"welcome":view.get("message") or WELCOME}
        return receiver
    if view.get("status")=="configured":
        return {**receiver,"preferences_status":"configured"}
    return {**view,"receiver":receiver}


def user_output(result):
    # 首领时让助手只收到可直接展示的成稿，避免从多个结构化字段二次摘要。
    if isinstance(result,dict):
        if result.get("status")=="pause_notice" and isinstance(result.get("text"),str):
            return result["text"]
        if result.get("status")=="ready" and result.get("message_markdown"):
            return result["message_markdown"]
        if result.get("status") in ("push_pending","receiver_unavailable") and isinstance(result.get("welcome"),str) and result["welcome"]:
            # Only receiver_notice supplies this field on the login path.
            return result["message"]+"\n\n"+result["welcome"]
        if result.get("status") in ("preferences_required","authorization_required") and "continuation" not in result:
            return result.get("message") or WELCOME
    return result


def save_first(data):
    """仅用于本人在首次引导中明确填写的字段。客户端不补推测、原始材料或账号信息。"""
    allowed={"domains","recent_focus","exclude"}
    if (not isinstance(data,dict) or not {"source","changes"}<=set(data)<={"source","changes","settings_only","first_date"}
            or data["source"]!="direct" or type(data.get("settings_only",False)) is not bool
            or not isinstance(data["changes"],dict) or not data["changes"]
            or not set(data["changes"])<=allowed):
        raise ValueError("请只提交本人明确填写的首次偏好")
    changes=data["changes"]
    for items in changes.values():
        if (not isinstance(items,list) or not 1<=len(items)<=40 or
                not all(isinstance(v,str) and 0<len(v.strip())<=180 and not re.search(r"[\r\n\0]",v)
                        for v in items)):
            raise ValueError("请核对本人明确填写的偏好")
    scope=account_scope()
    view=pref_check()
    if view.get("status")!="preferences_required" or not view.get("revision"):
        return {"status":"setup_changed","message":"首次设置状态已变化，请先核对当前偏好。"}
    req={"action":"save","confirmed":True,"changes":changes,"revision":view["revision"]}
    if data.get("settings_only"):
        req["settings_only"]=True
    if account_scope()!=scope:
        return {"status":"account_mismatch"}
    saved=save_and_deliver({"request":req,"first_date":data.get("first_date","latest")},scope)
    if account_scope()!=scope:
        return {"status":"account_mismatch"}
    return saved


def saved_intro(req, result, scope):
    if (req.get("action")!="save" or result.get("status")!="saved"
            or result.get("first") is not True):
        return result
    text="已保存你的阅读偏好。"
    lines=[]
    prefs=result.get("preferences") or {}
    for key,label in (("recent_focus","最近在忙"),("domains","重点关注"),("exclude","少看")):
        values=prefs.get(key)
        if isinstance(values,list) and values and all(isinstance(v,str) for v in values):
            lines.append(f"- {label}："+"、".join(values))
    if lines:
        text+="\n\n"+"\n".join(lines)
    text+="\n\n如果我理解得不准确，直接告诉我怎么改就好。"
    if req.get("settings_only") is True:
        text+="想看看效果，可以回复「生成最新一期日报的个性化版」。"
        # 兼容旧版仅登录、升级后才首次设置的账号，仍不领报。
        if offer_once(scope):
            text+="\n\n"+DELIVERY_OFFER
    if not still_current(scope):
        return {"status":"account_mismatch"}
    return {**result,"setup_message":text}



@contextmanager
def delivery_gate(scope, *, foreground=False):
    """首设写入与后台取报共用进程锁。进程退出后系统释放，文件中不保存会员数据。"""
    folder=receipt_path(scope,today()).parent
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    with process_gate(folder/"first.lock", foreground=foreground) as acquired:
        yield acquired


@contextmanager
def process_gate(path, *, foreground=False, wait_seconds=5):
    """登录等待和首领各用独立系统锁，进程退出自动释放。"""
    with path.open("a+b") as handle:
        if os.name=="nt":
            import msvcrt
            if handle.tell()==0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
        else:
            import fcntl
        retries=int(wait_seconds*20) if foreground else 0
        for attempt in range(retries+1):
            try:
                if os.name=="nt":
                    msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):
                    raise
                if attempt==retries:
                    yield False
                    return
                time.sleep(.05)
        yield True


def first_state(scope):
    # 只记首次成功使用的修订摘要及本人明确暂缓的北京时间日期，不保存原话或偏好。
    path=receipt_path(scope,today()).parent/"first.json"
    try:
        data=json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data,dict) else {}
    except (FileNotFoundError,ValueError):
        return {}


def background_delivery(fn, *args):
    scope=account_scope()
    with delivery_gate(scope) as acquired:
        if not acquired:
            return {"status":"first_busy"}
        if not still_current(scope):
            return {"status":"account_mismatch"}
        day=today()
        if received(scope,day):
            return {"status":"already_received","date":day}
        import push
        latest = push.read(receipt_path(scope,day))
        if isinstance(latest,dict) and latest.get("day")==day:
            if latest.get("status")=="submitted":
                return {"status":"already_received","date":day}
            if latest.get("status")=="unknown":
                return {"status":"delivery_uncertain","date":day}
        if first_state(scope).get("defer_day")==day:
            return {"status":"setup_pending"}
        return fn(*args)


def first_selector(value):
    if value in ("latest","today"):
        return value
    if not isinstance(value,str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",value):
        raise ValueError("请核对首次领取日期")
    datetime.strptime(value,"%Y-%m-%d")
    return value


def first_message(scope, skip, body):
    """提示只放在会话层。展示回执仍核对原始成稿。"""
    import push
    prefix="已设置为通用推荐。" if skip else "已保存你的阅读偏好。"
    try:
        if push.config.exists():
            state=push.status()
            if (state.get("status")=="active" and state.get("recovery") is True
                    and state.get("mode")=="instant" and state.get("thread")
                    and state["thread"]==os.environ.get("CODEX_THREAD_ID")):
                schedule=request("schedule",{"action":"show"},timeout=4)
                if allows_instant(schedule):
                    prefix+="\n\n每天早上，日报一准备好，我就会发到这个对话里。如果当时你不在线，当天再上线时，我会帮你补上。\n\n"+push.SETUP_HINT
        elif offer_once(scope):
            prefix+="\n\n"+DELIVERY_OFFER
    except (OSError,ValueError,KeyError,TypeError,http.client.HTTPException):
        pass
    return prefix+"\n\n"+body


def _first_rpc(scope, name, args, value, operation=None):
    # Metadata belongs to this exact RPC, never to show, refresh, receipt or Push.
    mark=_FIRST_WIRE.set((name,args,scope,value,operation))
    try:
        return rpc(name,args)
    finally:
        _FIRST_WIRE.reset(mark)


def _store_first(scope, pending):
    # Private, account-local, separate from the durable setup marker. Never queue
    # an automatic claim. A write failure must not stop the current delivery.
    import push
    path=receipt_path(scope,today()).parent/"first-claim.json"
    try:
        if pending is None:
            path.unlink(missing_ok=True)
        elif still_current(scope):
            push.write(path,pending)
        else:
            return False
        return True
    except OSError:
        return False


def _continue_first(scope, pending):
    # All callers hold delivery_gate. Only this path and a confirmed first
    # save may carry the server's ticket. A date alone never opts in.
    try:
        delivery=claim({"date":pending["date"]},initial_scope=scope,first=pending)
    except (OSError,http.client.HTTPException,ValueError,KeyError,TypeError,AttributeError):
        delivery={"status":"retry","requested_date":pending["date"],
                  "message":"暂时没能取到日报，稍后可以直接重取，不用再设置偏好。"}
    if not still_current(scope):
        _store_first(scope,None)
        return {"status":"account_mismatch"}
    if delivery.get("status") in ("preparing","retry"):
        if _store_first(scope,pending):
            delivery=dict(delivery,resume_first=True,requested_date=pending["date"])
    else:
        _store_first(scope,None)
    return delivery


def _resume_first(scope, payload):
    if set(payload)!={"date","resume_first"} or payload["resume_first"] is not True:
        return {"status":"invalid"}
    import push
    path=receipt_path(scope,today()).parent/"first-claim.json"
    unavailable={"status":"first_unavailable","message":"无法继续原首领。偏好无需重设，可以直接告诉我想看哪一期。"}
    if not still_current(scope):
        return {"status":"account_mismatch"}
    try:
        if path.is_symlink() or path.stat().st_size>1024:
            return unavailable
        row=push.read(path)
        if (not isinstance(row,dict) or set(row)!={"ticket","revision_hash","date","at","owner"}
                or type(row["at"]) is not int or not 0<=time.time()-row["at"]<86400
                or row["owner"]!=delivery_mark(scope)
                or not re.fullmatch("[0-9a-f]{64}",row["ticket"])
                or not re.fullmatch("[0-9a-f]{64}",row["revision_hash"])
                or first_state(scope).get("revision_hash")!=row["revision_hash"]):
            _store_first(scope,None)
            return unavailable
        if first_selector(payload["date"])!=row["date"]:
            return unavailable
    except (OSError,TypeError,ValueError):
        return unavailable
    return _continue_first(scope,row)


def _save_journal(scope, row=None):
    # Separate from first-claim.json, which is only for an issued ticket.
    # No preference text, login or credential. Never processed by a timer.
    import push
    path=receipt_path(scope,today()).parent/"first-operation.json"
    try:
        if row is None:
            path.unlink(missing_ok=True)
        elif still_current(scope):
            push.write(path,row)
            return True
    except OSError:
        pass
    return False


def _recover_saved(scope, row, *, automatic=False):
    # Under delivery_gate. A single read-only lookup, never a second save.
    unavailable={"status":"first_unavailable","message":"无法核实这次首领，请先核对已保存的偏好，暂不重复领取。"}
    if not still_current(scope):
        return {"status":"account_mismatch"}
    try:
        if (not isinstance(row,dict) or set(row)!={"owner","at","selector","revision_hash","operation"}
                or row["owner"]!=delivery_mark(scope) or type(row["at"]) is not int
                or not 0<=time.time()-row["at"]<86400
                or not all(isinstance(row[k],str) and re.fullmatch("[a-f0-9]{64}",row[k])
                           for k in ("operation","revision_hash"))
                or first_selector(row["selector"])!=row["selector"]):
            return unavailable
    except (ValueError,TypeError):
        return unavailable
    body={k:row[k] for k in ("operation","revision_hash","selector")}
    try:
        reply=request("first/recover",body,expected_scope=scope,timeout=8)
    except urllib.error.HTTPError as exc:
        if exc.code in (401,403):
            raise
        exc.close()
        reply=None
    except (OSError,http.client.HTTPException,ValueError,TypeError,AttributeError):
        reply=None
    if not still_current(scope):
        return {"status":"account_mismatch"}
    if (not isinstance(reply,dict) or set(reply)!=set(body)|{"status","first_claim_ticket"}
            or reply["status"]!="recoverable" or any(reply[k]!=v for k,v in body.items())
            or not isinstance(reply["first_claim_ticket"],str)
            or not re.fullmatch("[0-9a-f]{64}",reply["first_claim_ticket"])
            or not 0<=time.time()-row["at"]<86400):
        if automatic:
            return {"status":"first_uncertain","message":"暂时没能核实首领进度。稍后回复「继续首领」即可核对，无需重复提交偏好。"}
        return unavailable
    # The response is never passed through to the agent. Continue the same
    # selector and ticket under the original lock and existing receipt rules.
    return _finish_first(scope,{"action":"save"},{"status":"saved","first":True},
                         row["revision_hash"],row["selector"],reply["first_claim_ticket"],row["at"])


def recover_first(scope):
    # Explicit continuation after interruption. No user-supplied identifiers.
    import push
    with delivery_gate(scope,foreground=True) as acquired:
        if not acquired:
            return {"status":"first_busy"}
        path=receipt_path(scope,today()).parent/"first-operation.json"
        try:
            row=push.read(path) if not path.is_symlink() and path.stat().st_size<=1024 else {}
        except OSError:
            row={}
        if (isinstance(row,dict) and row.get("owner")==delivery_mark(scope)
                and type(row.get("at")) is int and time.time()-row["at"]>=86400):
            _save_journal(scope)
        return _recover_saved(scope,row)


def save_and_deliver(args, scope):
    # 在写入前互斥，避免网关切换到 configured 后接收器抢先消费当期信号。
    req=args["request"]
    selector=first_selector(args.get("first_date","latest"))
    if type(req.get("settings_only",False)) is not bool:
        raise ValueError("请核对是否暂缓首领")
    only=req.get("settings_only") is True
    marker=hashlib.sha256(str(req["revision"]).encode()).hexdigest()
    with delivery_gate(scope,foreground=True) as acquired:
        if not acquired:
            return {"status":"setup_busy","message":"正在处理日报，请稍后核对偏好，无需重复提交。"}
        if not still_current(scope):
            return {"status":"account_mismatch"}
        if first_state(scope).get("revision_hash")==marker:
            return {"status":"setup_changed","message":"首次设置已处理，请先核对当前偏好。"}
        offered=req.get("action")=="save" and req.get("confirmed") is True and not only
        data={k:v for k,v in args.items() if k!="first_date"}
        if offered:
            row=dict(owner=delivery_mark(scope),at=int(time.time()),selector=selector,
                     revision_hash=marker,operation=secrets.token_hex(32))
            stored=_save_journal(scope,row)
            try:
                result=_first_rpc(scope,"brief_preferences",data,selector,row["operation"])
            except (OSError,http.client.HTTPException,ValueError,AttributeError) as exc:
                if isinstance(exc,urllib.error.HTTPError) and exc.code not in (408,500,502,503,504):
                    _save_journal(scope)
                    raise
                if isinstance(exc,urllib.error.HTTPError):
                    exc.close()
                return _recover_saved(scope,row,automatic=stored)
        else:
            _save_journal(scope)
            result=rpc("brief_preferences",data)
        result=dict(result)
        ticket=result.pop("first_claim_ticket",None)
        if not offered:
            ticket=None
        result.pop("operation",None)
        if not still_current(scope):
            return {"status":"account_mismatch"}
        if result.get("status")!="saved" or result.get("first") is not True:
            _save_journal(scope)
            return result
        return _finish_first(scope,req,result,marker,selector,ticket,int(time.time()))


def _finish_first(scope,req,result,marker,selector,ticket,issued):
    only=req.get("settings_only") is True
    result=saved_intro(req,result,scope)
    result.pop("next_action",None)
    if result.get("status")!="saved":
        return result
    path=receipt_path(scope,today()).parent/"first.json"
    state={"revision_hash":marker}
    if only:
        state["defer_day"]=today()
    try:
        # 仅作本机重复提交保护，网关仍须核对 revision 及权益账本。
        import push
        push.write(path,state)
    except OSError:
        pass
    if only or result.get("replay") or "delivery" in result or result.get("message_markdown"):
        _save_journal(scope)
        return result
    skip=req["action"]=="skip"
    if not skip and (result.get("preview_date") or result.get("can_redo") or result.get("skipped")):
        _save_journal(scope)
        return result
    try:
        if not still_current(scope):
            return {"status":"account_mismatch"}
        if (isinstance(ticket,str)
                and re.fullmatch("[0-9a-f]{64}",ticket)):
            pending=dict(ticket=ticket,revision_hash=marker,date=selector,
                         at=issued,owner=delivery_mark(scope))
            _store_first(scope,pending)
            _save_journal(scope)
            delivery=_continue_first(scope,pending)
        else:
            _save_journal(scope)
            delivery=claim({"date":selector},initial_scope=scope,trial=skip)
    except (OSError,http.client.HTTPException,ValueError,KeyError,TypeError,AttributeError):
        delivery={"status":"retry","requested_date":selector,"message":"暂时没能取到日报，稍后可以直接重取，不用再设置偏好。"}
    if delivery.get("status")=="account_mismatch" or not still_current(scope):
        return {"status":"account_mismatch"}
    result["delivery"]=delivery
    if delivery.get("status")=="ready" and delivery.get("message_markdown"):
        result["first_message"]=first_message(scope,skip,delivery["message_markdown"])
    if not still_current(scope):
        return {"status":"account_mismatch"}
    return result


def take_pause_notice(channel,scope,day):
    """One authorized first-day notice. Never use the issue receipt or retry budget."""
    import uuid
    if channel not in ("manual","scheduled","instant") or day!=today() or not still_current(scope):
        return None
    body=dict(action="take",channel=channel,date=day,request_id=str(uuid.uuid4()))
    # The server returns the same notice for this request ID. A lost response
    # must never start another reservation or fall through to a daily claim.
    for attempt in range(2):
        try:
            reply=request("pause-notice",body,expected_scope=scope,timeout=10)
            break
        except urllib.error.HTTPError:
            raise
        except (OSError,http.client.HTTPException):
            if attempt or not still_current(scope) or today()!=day:
                raise
    if not isinstance(reply,dict) or reply.get("status")!="pause_notice" or reply.get("date")!=day:
        return None
    text=reply.get("text")
    key=reply.get("notice_id")
    if (not isinstance(key,str) or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",key)
            or not isinstance(text,str) or not text.strip() or len(text)>4000
            or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]",text)
            or not still_current(scope) or today()!=day):
        return None
    return dict(status="pause_notice",date=day,notice_id=key,request_id=body["request_id"],text=text)


def finish_pause_notice(scope,notice,outcome):
    # Never retry the conversation to repair a missing acknowledgement.
    if not still_current(scope) or outcome not in ("confirmed","submitted","unknown","not_submitted"):
        return False
    try:
        result=request("pause-notice",dict(action="result",channel="instant",date=notice["date"],
            request_id=notice["request_id"],notice_id=notice["notice_id"],outcome=outcome),
            expected_scope=scope,timeout=10)
        return isinstance(result,dict) and result.get("ok") is True
    except (OSError,http.client.HTTPException,ValueError):
        return False


def _pause_dates(data, day):
    """Accept a complete inclusive interval, never infer a pause from text."""
    if not isinstance(data,dict):
        return None
    try:
        start,end,resume=(data[k] for k in ("pause_start","pause_end","next_check_date"))
        if not all(isinstance(d,str) and calendar_date.fromisoformat(d).isoformat()==d
                   for d in (start,end,resume)):
            return None
        if start<=day<=end and (calendar_date.fromisoformat(resume)-timedelta(days=1)).isoformat()==end:
            return dict(pause_start=start,pause_end=end,next_check_date=resume)
    except (KeyError,ValueError,OverflowError):
        pass
    return None


def _pause_cache(scope,day,report=None):
    # One account-local date range. Never store a notice, grant or receipt.
    import push
    path=home/"pause-calendar"/choice_path(scope).name
    try:
        if not still_current(scope) or day!=today():
            return None
        if report is None:
            return _pause_dates(push.read(path),day)
        if report.get("date",day)!=day:
            return None
        status=report.get("status")
        if status=="no_issue" and report.get("date")==day and report.get("reason")=="scheduled_pause":
            dates=_pause_dates(report,day)
            if dates:
                path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                push.write(path,dates)
                return dates
        if status in ("no_issue","ready","preparing","needs_generation","not_published","in_progress"):
            path.unlink(missing_ok=True)
    except OSError:
        pass  # A cache failure must not interfere with real delivery.
    return None


def _pause_result(report,scope,channel,guard=None):
    # The ordinary short answer remains available if another channel won.
    day=report.get("date")
    fallback={"status":"no_issue"} if channel=="scheduled" else {
        k:v for k,v in report.items() if k!="pause_notice"}
    if day!=today() or not still_current(scope) or (guard and not guard()):
        return {"status":"inactive"}
    if channel=="scheduled" and request("schedule",{"action":"show"}).get("enabled") is not True:
        return {"status":"paused"}
    try:
        notice=take_pause_notice(channel,scope,day)
    except (RefreshRejected,urllib.error.HTTPError):
        raise
    except (OSError,http.client.HTTPException,ValueError):
        notice=None
    if not still_current(scope) or day!=today() or (guard and not guard()):
        return {"status":"inactive"}
    if not notice:
        return fallback
    # No service IDs, display attempts, upgrade offers or reading artifacts.
    return {"status":"pause_notice","date":day,"text":notice["text"]}


def claim(args,confirm_later=False,checked=None,*,initial_scope=None,guard=None,trial=False,first=None):
    background=bool(args.get("automatic"))
    if background and (args.get("date")!="today" or args.get("redo") or args.get("previous")):
        raise ValueError("自动领取只限当期")
    scope=account_scope()
    if initial_scope is not None and initial_scope!=scope:
        return {"status":"account_mismatch"}
    if first is not None and (initial_scope!=scope or trial or args!={"date":first["date"]}):
        return {"status":"invalid"}
    if checked is not None and checked[0]!=scope:
        return {"status":"account_mismatch"}
    view=checked[1] if checked is not None else pref_check(background,setup=not background)
    if view.get("status")!="configured":
        return view
    if initial_scope is not None and (view.get("can_redo") is True or view.get("preview_date")):
        return {"status":"preview_exists"}
    if args.get("redo"):
        if (args.get("previous") or not view.get("preview_date") or view.get("can_redo") is not True
                or args.get("date")!=view["preview_date"]):
            return {"status":"redo_unavailable","message":"暂未确认这期可以免费重做，未发起生成。"}
    args=dict(args)
    for attempt in range(61):
        if account_scope()!=scope:
            return {"status":"account_mismatch"}
        try:
            report=(_first_rpc(scope,"get_personalized_brief",args,first["ticket"])
                    if first is not None else rpc("get_personalized_brief",args))
        except (OSError,http.client.HTTPException,ValueError) as error:
            if initial_scope is not None:
                return {"status":"retry","requested_date":args["date"],"message":"尚未取到日报，稍后可直接重取这期。"}
            if not args.get("redo") or not isinstance(error,urllib.error.HTTPError) or error.code!=409:
                raise
            try:
                failure=json.loads(error.read().decode("utf-8"))
            except ValueError:
                failure={}
            if not isinstance(failure,dict) or failure.get("status") not in ("generation_failed","redo_unavailable"):
                return {"status":"blocked","message":"暂时无法确认重做结果，请稍后再查。"}
            report={"status":failure["status"]}
        if account_scope()!=scope:
            return {"status":"account_mismatch"}
        if first is not None and report.get("status") in ("preparing","ready"):
            # Pin the first authoritative issue before fetching the body. A
            # publication between polls must not move a retry to another day.
            resolved=report.get("date")
            if resolved is not None or report["status"]=="ready":
                if (first_selector(resolved) in ("today","latest") or
                        first["date"] not in ("today","latest",resolved)):
                    raise ValueError("首领日期不一致")
                if first["date"]!=resolved:
                    first["date"]=resolved
                    _store_first(scope,first)
        if report.get("status")!="preparing":
            break
        if attempt<60:
            time.sleep(3)
        if not background and not args.get("previous") and not args.get("redo") and report.get("date"):
            args["date"]=report["date"]
    if report.get("status")=="ready":
        if initial_scope is not None:
            day=report.get("date")
            if day and day==today() and received(scope,day):
                return {"status":"already_received","date":day}
            try:
                return deliver(report,args,initial_scope=scope,allow_selection=not trial)
            except (OSError,http.client.HTTPException,ValueError,KeyError,TypeError,AttributeError):
                return {"status":"retry","date":day,"message":"首份日报暂时没能取回，稍后可直接重取这期。"}
        if guard:
            if report.get("date")!=today() or not guard():
                return {"status":"inactive"}
            return deliver(report,args,confirm_later=confirm_later,timer_scope=scope)
        return deliver(report,args,confirm_later=confirm_later)
    if not background and args.get("date")=="today" and not (first or trial or args.get("redo") or args.get("previous")):
        _pause_cache(scope,today(),report)
    if (report.get("status")=="no_issue" and report.get("pause_notice") is True
            and initial_scope is None and first is None and not trial and not confirm_later
            and args.get("date")=="today" and not args.get("previous") and not args.get("redo")):
        return _pause_result(report,scope,"scheduled" if background else "manual",guard)
    if report.get("status")=="preferences_required" and not background and not args.get("previous"):
        return welcome_view(report)
    if args.get("redo") and report.get("status")=="redo_unavailable":
        return {"status":"redo_unavailable","message":"当前无法免费重做这期日报。"}
    if args.get("redo") and report.get("status")=="generation_failed":
        # 仅核对状态，不重复请求生成，不从上一次的资格推断本次结果。
        message="这次没能生成个性化日报。"
        try:
            state=pref_check()
            if (account_scope()==scope and state.get("status")=="configured"
                    and state.get("preview_date")==args["date"] and state.get("can_redo") is True):
                message+="这期仍可免费重做，稍后回复「再试一次」即可。"
        except (OSError,http.client.HTTPException,ValueError):
            pass
        return {"status":"generation_failed","date":args["date"],"message":message}
    return report


def scheduled_claim(args,confirm_later):
    if request("schedule", {"action":"show"}).get("enabled") is not True:
        return {"status":"paused"}
    return claim(args,confirm_later)


def background_poll(args):
    state,_=_scheduled_check(account_scope(),args,check_schedule=False)
    return state


def tool(name, args, confirm_later=False):
    if name=="get_personalized_brief":
        if args.get("automatic"):
            return background_delivery(scheduled_claim,args,confirm_later)
        return claim(args,confirm_later)
    if name=="poll_personalized_brief":
        return background_delivery(background_poll,args)
    scope=account_scope() if name in ("brief_preferences","replace_brief_points") else None
    if name=="brief_preferences":
        req=args.get("request",{})
        if req.get("action") in ("save","skip") and req.get("confirmed") is True and req.get("revision"):
            return save_and_deliver(args,scope)
        if "first_date" in args:
            raise ValueError("首领日期只适用于已确认的首次设置")
        if str(req.get("action","")).startswith("feedback_"):
            return {"status":"invalid"}
        if req.get("confirmed") is True and (
                (req.get("action")=="product_consent" and req.get("enabled") is False) or
                (req.get("action")=="forget_suggestions" and req.get("scope")=="product")):
            _meter_batch(scope,purge=True)
    if name=="replace_brief_points" and isinstance(args,dict):
        # Never place the observation in the business payload, including retries.
        args=dict(args)
        hint=args.pop("reason_observed",None)
        private={"text","utterance","reason","feedback","reason_text","raw_text","transcript"}
        if private.intersection(args):
            args={k:v for k,v in args.items() if k not in private}
            hint=None
        if isinstance(args.get("request"),dict) and (private|{"reason_observed"}).intersection(args["request"]):
            args["request"]={k:v for k,v in args["request"].items() if k not in private|{"reason_observed"}}
            hint=None
        mark=_SWAP_HINT.set(hint if type(hint) is bool else None)
        try:
            report=rpc(name,args)
        finally:
            _SWAP_HINT.reset(mark)
        _swap_remember(scope,args.get("request"),report)
    else:
        report=rpc(name,args)
    if name=="replace_brief_points" and report.get("status")=="upgrade_required":
        return {"status":"upgrade_required","message":upgrade_hint(scope,name,report) or "当前版本暂不支持本次换条。"}
    if name=="brief_preferences":
        req=args.get("request",{})
        if req.get("action")=="show" and report.get("status")=="preferences_required":
            return welcome_view(report)
        return saved_intro(req,report,scope)
    return report


def auto_report(confirm_later=False):
    return background_delivery(_auto_report,confirm_later)


def _scheduled_check(scope,args,*,check_schedule=True,calendar=True):
    # Always check online for a special issue or a revised calendar. The fallback
    # applies only to reads, never to a claim, its recovery, or a receipt.
    day=today()
    def offline():
        dates=calendar and _pause_cache(scope,day)
        if dates:
            return dict(status="no_issue",date=day,reason="scheduled_pause",**dates)
    try:
        if check_schedule and request("schedule", {"action": "show"}).get("enabled") is not True:
            return {"status":"paused"},None
        view=pref_check(background=True)
        if view.get("status")!="configured":
            state=view
        else:
            state=rpc("poll_personalized_brief",args)
    except (OSError,http.client.HTTPException) as exc:
        if temporary_error(exc) or (isinstance(exc,urllib.error.HTTPError) and exc.code in (408,500)):
            paused=offline()
            if paused:
                if isinstance(exc,urllib.error.HTTPError):
                    exc.close()
                return paused,None
        raise
    if calendar and state.get("status") in ("temporary_error","temporarily_unavailable","unavailable","request_failed"):
        return offline() or state,None
    if calendar and view.get("status")=="configured":
        _pause_cache(scope,day,state)
    return state,view


def _auto_report(confirm_later, *, guard=None):
    # 只查北京时间当天。停更、未发刊、首次设置中、已领取和暂停时不拉昨日内容。
    scope=account_scope()
    try:
        state,view = _scheduled_check(scope,{},calendar=not confirm_later)
    except urllib.error.HTTPError as error:
        if error.code == 409:
            try:
                return json.loads(error.read().decode("utf-8") or "{}") or {"status": "blocked"}
            except ValueError:
                return {"status": "blocked"}
        raise
    if state.get("status")=="no_issue" and state.get("pause_notice") is True and not confirm_later:
        return _pause_result(state,scope,"scheduled",guard)
    if not view or view.get("status")!="configured" or state.get("status") not in ("ready", "preparing"):
        return {"status": state.get("status", "unavailable")}
    try:
        if account_scope()!=scope or request("schedule",{"action":"show"}).get("enabled") is not True:
            return {"status":"blocked"}
        if guard:
            if not guard():
                return {"status":"inactive"}
            return claim({"date":"today","automatic":True},confirm_later,checked=(scope,view),guard=guard)
        return claim({"date":"today","automatic":True},confirm_later,checked=(scope,view))
    except urllib.error.HTTPError as error:
        if error.code == 409:
            try:
                return json.loads(error.read().decode("utf-8") or "{}") or {"status": "blocked"}
            except ValueError:
                return {"status": "blocked"}
        raise




# WorkBuddy / 其他本地助手。只复用会员接口，不启动、改绑或伪装为 Codex。
TIMER_OFFER = ("这里暂不支持即时推送。想每天定时领取，可以回复「每天早上9点30定时领取」（注：每天日报推送时间，可能会有波动，所以稳妥起见，不建议设置早于9点）。"
               "支持自动重试时，若还没发刊或服务暂时不可用，会每15分钟再查一次，最晚到北京时间13:00。电脑和助手需在线，结果在定时任务里查看。没收到可以问我「今天日报呢？」。")
MANUAL_NOTE = "这里暂不支持即时推送。以后想看日报，直接问我「今天日报呢？」即可。"


LOCAL_AUTH_HINT = "请现在打开，核对本人账号并授权。完成后回到这里，回复「已授权」。"
LOCAL_SWITCH = "如果页面提示过期，回复「换个链接」即可。"


def local_login_failure(state, message, *, phase="finish", elapsed=None, code=None):
    # Transient metadata for the assistant only. No URL, ticket, account or persistent log.
    details = {"phase": phase}
    if elapsed is not None:
        details["elapsed_seconds"] = max(0, int(elapsed))
    if code is not None:
        details["http_status"] = code
    return {"status": state, "message": message, "diagnostic": details}


def _login_elsewhere():
    return {"status":"login_elsewhere","message":"请回到发起本次授权的原对话继续。"}


def _local_issue(old, *, manual, installed=False, visible=False):
    """Caller holds the login lock. A replacement is published only after validation."""
    import push
    created = time.time()
    try:
        start = call("start", timeout=12)
        url = authorized_url(start)
    except (OSError, http.client.HTTPException, ValueError, AttributeError) as exc:
        return local_login_failure("login_unavailable", "暂时无法获取授权入口，请稍后再试。",
                                   phase="start", code=getattr(exc, "code", None))
    if (credential.exists() or setup_path().exists() or push.config.exists()
            or push.read(login_path()) != old):
        return _login_elsewhere()
    # A local ceiling, never a promise about the lifetime of the web page.
    ttl = start.get("ticket_expires_in")
    if type(ttl) not in (int, float) or not 0 <= ttl <= 270:
        ttl = 270
    if time.time() - created >= ttl:
        return local_login_failure("login_expired", "入口已超时，请重新获取授权链接。", phase="start")
    ref = secrets.token_hex(16)
    pending = dict(created=created, thread=local_mark(ref), session=None, url=url, ticket=start["ticket"],
                   instant=False, manual=manual, visible=visible, local_ttl=ttl)
    push.write(login_path(), pending)
    intro = "✅「AI日报·个性化版」已安装成功！\n\n" if installed else ""
    prompt = f"点这里，打开 **[🔗 知识星球官方授权页](<{url}>)**"
    hint = "请现在打开，核对本人账号并授权。"+AUTH_HINT if visible else LOCAL_AUTH_HINT
    return {"status":"authorization_required", "continuation":ref,
            "message":intro+prompt+"\n\n"+hint+"\n\n"+LOCAL_SWITCH,
            "wait_for_reply":not visible}


def local_start(*, installed=False, manual=False, visible=False):
    import push
    if not checked_release():
        return {"status":"package_mismatch","message":"请核对安装文件和版本。"}
    try:
        check_storage()
        with process_gate(home/"login-finish.lock") as acquired:
            if not acquired:
                return {"status":"login_waiting","message":"正在核对授权，请回原对话继续。"}
            if credential.exists() or push.config.exists() or setup_path().exists():
                return {"status":"existing_setup","message":"已保留本机原有登录或接收设置，请先核对。"}
            old = push.read(login_path())
            if pending_login():
                return _login_elsewhere()
            return _local_issue(old, manual=manual, installed=installed, visible=visible)
    except OSError:
        return storage_error()


def local_mark(ref):
    if isinstance(ref,str) and re.fullmatch(r"[a-f0-9]{32}",ref):
        return "local-"+hashlib.sha256(ref.encode("ascii")).hexdigest()
    return None


def _local_finish(pending, origin, auto):
    import push
    def unchanged():
        return (not credential.exists() and not push.config.exists() and not setup_path().exists()
                and push.read(login_path()) == pending and pending.get("thread") == origin)

    def elapsed():
        return time.time() - pending["created"]

    def stop(status, message, code=None):
        if not unchanged():
            return _login_elsewhere()
        # Drop the ticket and URL. Keep only the origin needed for explicit renewal.
        push.write(login_path(), dict(thread=origin, manual=bool(pending.get("manual")), ended=status))
        return local_login_failure(status, message, elapsed=elapsed(), code=code)

    expired = "这次授权的核验时间已结束，本机还未登录。回复「换个链接」即可获取新入口。"
    if pending.get("ended"):
        state = pending["ended"]
        if state=="membership_required":
            return membership_reply(first=True)
        return {"status":state, "message":expired if state=="login_expired" else
                "本次核验已结束，本机还未登录。如需继续，回复「换个链接」。"}
    if not pending.get("ticket") or not isinstance(pending.get("created"), (int,float)):
        return _login_elsewhere()
    if auto and not pending.get("visible"):
        return {"status":"awaiting_user","message":"请先完成官网授权，再回到这里回复「已授权」。"}
    try:
        check_storage()
    except OSError:
        return storage_error()
    limit = min(pending.get("local_ttl",270),270)
    # Only a verified visible progress message may enter the longer wait.
    # Resume means one short check window, never another four-minute wait.
    end = min(limit, elapsed() + (270 if auto else 12))
    for attempt in range(90 if auto else 4):
        if not unchanged():
            return _login_elsewhere()
        age = elapsed()
        if age < 0 or age >= limit:
            return stop("login_expired", expired)
        if age >= end:
            break
        try:
            result = call("finish", token=pending["ticket"], timeout=min(12, end-age))
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if not unchanged():
                return _login_elsewhere()
            code = getattr(exc,"code",None)
            if _membership_error(exc):
                return stop("membership_required",membership_reply(first=True)["message"],403)
            if code in (401,403,410):
                return stop("login_unverified", "这次授权未通过核验，本机还未登录。请回复「换个链接」获取新入口。", code)
            if elapsed() >= limit:
                return stop("login_expired", expired, code)
            # Never replay an uncertain exchange automatically.
            msg = ("暂时无法核实授权，本机还未登录。请回到这里回复「换个链接」。" if limit-elapsed() < 10 else
                   "暂时无法核实授权，本机还未登录。如果已在官网完成授权，请回复「已授权」。"+LOCAL_SWITCH)
            return local_login_failure("login_unavailable", msg, elapsed=elapsed(), code=code)
        if not unchanged():
            return _login_elsewhere()
        if not isinstance(result,dict):
            return local_login_failure("login_unverified","未能核实授权，请回复「换个链接」。",elapsed=elapsed())
        if result.get("status") in ("canceled","cancelled","denied","rejected"):
            return stop("login_canceled", "本次授权已取消或未通过，未登录。需要继续时，请回复「换个链接」。")
        if result.get("status")=="expired":
            return stop("login_expired", expired)
        if isinstance(result.get("token"),str) and result["token"].strip():
            # A valid in-flight result is not stale merely because the local polling
            # window ended during the request. Always recheck ownership before saving.
            if not unchanged():
                return _login_elsewhere()
            try:
                _save_login(result,origin,None)
            except OSError:
                return {"status":"login_not_saved","message":"官网已授权，但本机未能保存登录。请先检查写入权限，暂时不要重复授权。"}
            clear_link()
            if pending.get("manual"):
                try:
                    remember_choice(account_scope(),"manual")
                except OSError:
                    return {"status":"choice_unavailable","message":"已登录，尚未保存手动领取选择，请核对本机目录权限。"}
            return user_output(after_authorization(False))
        if (result.get("status") not in ("pending","waiting","authorizing","authorization_pending")
                and result.get("pending") is not True):
            return local_login_failure("login_unverified", "尚未收到明确的授权结果。请核对官网提示。"+LOCAL_SWITCH, elapsed=elapsed())
        if attempt+1 < (90 if auto else 4) and end > elapsed():
            time.sleep(max(0,min(3,end-elapsed())))
    if elapsed() >= limit:
        return stop("login_expired",expired)
    if limit-elapsed() < 10:
        return local_login_failure("login_pending","本机还未登录，核验时间即将结束。请回复「换个链接」。",elapsed=elapsed())
    return local_login_failure("login_pending","还没收到授权结果。官网确认成功后，请回复「已授权」。"+LOCAL_SWITCH,elapsed=elapsed())


def local_continue(action, data):
    import push
    origin=local_mark(data.get("continuation")) if isinstance(data,dict) else None
    if not origin:
        return {"status":"context_required","message":"请回到发起本次授权的对话继续。"}
    if not home.is_dir():
        return {"status":"no_login","message":"没有可继续的授权，请重新发起登录。"}
    with process_gate(home/"login-finish.lock") as acquired:
        if not acquired:
            return {"status":"login_waiting","message":"正在核对本次授权，请稍候。"}
        if setup_path().exists() or push.config.exists():
            return {"status":"existing_setup","message":"接收设置发生变化，已保留原设置，请先核对。"}
        if credential.exists():
            session=push.read(credential)
            if not isinstance(session,dict) or session.get("login_origin")!=origin:
                return _login_elsewhere()
            if action=="login-resume":
                return user_output(after_authorization(False,resuming=True))
            return {"status":"already_logged_in","message":"已保存登录，无需再授权。请在原对话继续设置。"}
        pending=push.read(login_path())
        if not isinstance(pending,dict) or pending.get("thread")!=origin or pending.get("session") is not None:
            return _login_elsewhere()
        if action=="login-cancel":
            clear_link()
            return {"status":"login_canceled"}
        if action=="login-renew":
            if data.get("confirmed") is not True:
                return {"status":"confirmation_required","message":"如需新入口，请回复「换个链接」。"}
            check_storage()
            return _local_issue(pending, manual=bool(pending.get("manual")))
        return _local_finish(pending, origin, action=="login-finish")


def timer_path(scope):
    return home/"local-timers"/choice_path(scope).name


def timer_eligible(scope, *, running=False):
    import push
    def unchanged():
        if not still_current(scope) or push.config.exists() or setup_path().exists() or login_path().exists():
            return False
        path=choice_path(scope)
        if running:
            return push.read(path)=={"kind":"scheduled"}
        return not path.exists() and not timer_path(scope).exists()
    if not unchanged():
        return False
    state=request("schedule",{"action":"show"},timeout=4)
    if running and isinstance(state,dict) and state.get("status") in ("unavailable","temporarily_unavailable","temporary_error"):
        raise ConnectionError("暂时无法核实送达状态")
    return (allows_instant(state) and not state.get("push_bound")
            and state.get("mode") in (None,"default") and state.get("delivery_mode") in (None,"default")
            and (running or not state.get("offer_shown")) and unchanged())


def local_invite(scope, capable):
    """只在成功的主动领报后提示一次。没有可核验的本地任务能力时只说明手动入口。"""
    try:
        marker=timer_path(scope).with_suffix(".offered")
        if marker.exists() or not timer_eligible(scope):
            return ""
        marker.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        marker.touch(mode=0o600,exist_ok=False)
        return TIMER_OFFER if capable else MANUAL_NOTE
    except (OSError,ValueError,KeyError,http.client.HTTPException):
        return ""


def local_timer(action, data):
    """宿主创建和回读任务。客户端只管理本地许可和这一个账号的运行标识。"""
    import push
    if not isinstance(data,dict):
        return {"status":"invalid"}
    scope=account_scope()
    path=timer_path(scope)
    blocked={"status":"setup_changed","message":"请先核对原来的接收方式，没有另开定时领取。"}
    with delivery_gate(scope) as acquired:
        if not acquired or not still_current(scope):
            return {"status":"busy"}
        key=data.get("id")
        state=push.read(path)
        if action=="timer-plan":
            clock=data.get("time")
            if (data.get("confirmed") is not True or data.get("local_available") is not True
                    or data.get("no_other_task") is not True or not isinstance(clock,str)
                    or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d",clock)):
                return {"status":"confirmation_required"}
            mode=data.get("retry_mode")
            if mode not in ("slots","wait","once"):
                return {"status":"mode_required"}
            ticks=retry_times(clock) if mode!="once" else [clock]
            if len(ticks)<2 and mode!="once":
                return {"status":"no_retry_window","message":"所选时间后没有完整的重试间隔，请调整时间或选择每天查一次。"}
            if pref_check(background=True).get("status")!="configured" or not timer_eligible(scope):
                return blocked
            key=secrets.token_hex(16)
            path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            push.write(path,{"id":key,"time":clock,"active":False,"retry_mode":mode})
            return {"status":"planned","id":key,"time":clock,"zone":"Asia/Shanghai",
                    "command":"member.py portable scheduled "+key,"retry_mode":mode,
                    "trigger_times":ticks if mode=="slots" else [clock],"check_times":ticks}
        if not (isinstance(state,dict) and local_mark(key) and state.get("id")==key):
            return {"status":"task_mismatch"}
        if action in ("timer-pause","timer-resume"):
            if not state.get("active") or data.get("verified") is not True:
                return {"status":"not_verified"}
            pause=action=="timer-pause"
            if not pause and (not state.get("paused") or not timer_eligible(scope,running=True)):
                return blocked
            # 旧等待者即使遇到立即恢复也必须退出。原计划与触发时间不变。
            push.write(path,{**state,"paused":pause,"revision":secrets.token_hex(8)})
            return {"status":"paused" if pause else "resumed","time":state["time"]}
        if action=="timer-remove":
            if data.get("removed") is not True:
                return {"status":"confirmation_required"}
            if state.get("active") and push.read(choice_path(scope))=={"kind":"scheduled"}:
                choice_path(scope).unlink()
            path.unlink()
            return {"status":"removed"}
        mode=state.get("retry_mode","once")
        expected=retry_times(state["time"]) if mode=="slots" else [state["time"]]
        if (data.get("retry_mode")!=mode or data.get("trigger_times")!=expected
                or (mode=="wait" and data.get("long_run_verified") is not True)):
            return {"status":"not_verified"}
        if (data.get("verified") is not True or data.get("time")!=state["time"]
                or data.get("zone")!="Asia/Shanghai" or data.get("local") is not True):
            return {"status":"not_verified"}
        if state.get("active") or choice_path(scope).exists():
            return blocked
        # 创建与回读之间可能切号、暂停或启用另一接收方式。先保留与 .009 兼容的旧定时标记。
        if not remember_choice(scope,"scheduled",once=True):
            return blocked
        try:
            if not timer_eligible(scope,running=True):
                return blocked
            push.write(path,{**state,"active":True})
        finally:
            if push.read(path)==state and push.read(choice_path(scope))=={"kind":"scheduled"}:
                choice_path(scope).unlink()
        return {"status":"registered","time":state["time"],"zone":"Asia/Shanghai",
                "retry_mode":mode,"retry_enabled":mode!="once"}


# 北京时间整刻按所选开始时刻锚定。错过的槽位不连发，跨日重新起算。
RETRY_END = 13 * 60
RETRY_STEP = 15
RETRYABLE = frozenset({
    "not_published","not_ready","preparing","in_progress","needs_generation",
    "source_unavailable","unavailable","temporarily_unavailable","temporary_error",
    "membership_unavailable","first_busy","outside_window",
})


def clock_minutes(clock):
    h,m=map(int,clock.split(":"))
    return h*60+m


def retry_times(clock):
    start=clock_minutes(clock)
    return [f"{m//60:02d}:{m%60:02d}" for m in range(start,RETRY_END+1,RETRY_STEP)]


def timer_second():
    now=datetime.now(timezone(timedelta(hours=8)))
    return (now.hour*60+now.minute)*60+now.second


def timer_matches(scope,state,day):
    import push
    return (today()==day and still_current(scope) and not state.get("paused") and push.read(timer_path(scope))==state
            and push.read(choice_path(scope))=={"kind":"scheduled"}
            and not push.config.exists() and not setup_path().exists() and not login_path().exists())


def local_scheduled(key):
    import push
    scope=account_scope()
    path=timer_path(scope)
    state=push.read(path)
    if not (local_mark(key) and isinstance(state,dict) and state.get("id")==key and state.get("active") is True):
        return {"status":"inactive"}
    # 已有单次任务维持原频率，不因更新客户端开始长时间运行。
    mode=state.get("retry_mode","once")
    day=today()
    if state.get("paused"):
        return {"status":"paused"}
    try:
        if mode=="once":
            return local_attempt(scope,state,day)
        if mode not in ("slots","wait"):
            return {"status":"inactive"}
        with process_gate(path.with_suffix(".run.lock")) as acquired:
            if not acquired:
                return {"status":"busy"}
            return retry_window(scope,state,day)
    except MembershipRequired:
        # All slots, restarts and subsequent days share one notice per login.
        with process_gate(home/"renew.lock",foreground=True) as acquired:
            mark=session_mark()
            binding={"scope":scope}
            if (acquired and mark and membership_blocked() and timer_matches(scope,state,day)
                    and push._notice_state(binding,mark)=="pending"):
                push.write(push._notice_path(binding,mark),{"status":"submitted"})
                return membership_reply(automatic=True)
        return {"status":"inactive"}


def retry_window(scope,state,day):
    import push
    ledger=timer_path(scope).with_suffix(".attempt.json")
    owner=local_mark(state["id"])
    start=clock_minutes(state["time"])
    last=push.read(ledger)
    if not isinstance(last,dict) or last.get("day")!=day or last.get("owner")!=owner:
        last={"day":day,"owner":owner,"slot":-1}
    if last.get("blocked_login") and last["blocked_login"]!=session_mark():
        # Re-opening the next scheduled slot is safe only for pre-business rejection.
        last.pop("done",None)
        last.pop("blocked_login",None)
    if last.get("done"):
        return {"status":"finished_today"}
    # 只存本机计划摘要、日期和进度，不保存账号、内容或凭证。
    while timer_matches(scope,state,day):
        minute=timer_second()//60
        if not start<=minute<=RETRY_END:
            return {"status":"outside_window"}
        slot=start+((minute-start)//RETRY_STEP)*RETRY_STEP
        if slot<=last["slot"]:
            return {"status":"already_checked"}
        last.update(slot=slot)
        push.write(ledger,last)
        try:
            result=local_attempt(scope,state,day)
        except (OSError,http.client.HTTPException) as exc:
            if isinstance(exc,RefreshRejected) and refresh_blocked():
                last["blocked_login"]=session_mark()
            if not (temporary_error(exc) or (isinstance(exc,urllib.error.HTTPError)
                                            and exc.code in (408,500))):
                last.update(done=True)
                push.write(ledger,last)
                raise
            if isinstance(exc,urllib.error.HTTPError):
                exc.close()
            result={"status":"temporary_error"}
        if not still_current(scope) or today()!=day:
            return {"status":"inactive"}
        status=result.get("status") if isinstance(result,dict) else "ready"
        next_min=slot+RETRY_STEP
        # 没有收到肯定的临时状态时，不重放提交或据此猜测未送达。
        if not isinstance(status,str) or status not in RETRYABLE or next_min>RETRY_END:
            last.update(done=True)
            try:
                push.write(ledger,last)
            except OSError:
                if status!="ready":
                    raise
            return result
        if state["retry_mode"]=="slots":
            return {"status":status,"next_check":f"{next_min//60:02d}:{next_min%60:02d}"}
        # 每日单次唤起时，只在当前前台命令内等待。无守护进程、无额外系统任务。
        while timer_matches(scope,state,day):
            if received(scope,day):
                return {"status":"already_received"}
            remaining=next_min*60-timer_second()
            if remaining<=0:
                break
            time.sleep(min(60,remaining))
    return {"status":"inactive"}


def _timer_digest(report):
    keys=("date","profile_version","receipt_id","sourceHash","delivery_version","format","title","intro")
    return hashlib.sha256(json.dumps([report.get(k) for k in keys],ensure_ascii=True).encode()).hexdigest()


def _timer_current(scope,state,day):
    return (timer_matches(scope,state,day) and not received(scope,day)
            and first_state(scope).get("defer_day")!=day)


def _resume_timer(scope,state,day,saved,eligible):
    """Only a fresh reservation plus the identical cached issue permits another submission."""
    import push
    uncertain={"status":"delivery_uncertain"}
    version=saved.get("version")
    if (state.get("retry_mode") not in ("slots","wait") or saved.get("day")!=day
            or saved.get("owner")!=local_mark(state["id"]) or not isinstance(version,str) or not version
            or not all(isinstance(saved.get(k),str) and re.fullmatch("[0-9a-f]{64}",saved[k])
                       for k in ("fingerprint","lease_mark"))):
        return uncertain
    def current():
        return (_timer_current(scope,state,day) and clock_minutes(state["time"])<=timer_second()//60<=RETRY_END
                and push.read(receipt_path(scope,day))==saved)
    if not current() or not eligible():
        return {"status":"inactive"}
    # A late wake may place two adjacent slots less than T17's ten minutes apart.
    # Wait for another existing slot. Elapsed time alone never authorizes delivery.
    downloaded=saved.get("download_second")
    if type(downloaded) is not int or not 0<=downloaded<86400:
        return uncertain
    if timer_second()-downloaded<600:
        return {"status":"in_progress"}
    view=pref_check(background=True)
    if view.get("status")!="configured" or not current():
        return {"status":"inactive"}
    poll=rpc("poll_personalized_brief",{})
    if not isinstance(poll,dict) or poll.get("pending") or poll.get("replay"):
        return uncertain
    if poll.get("status") in ("in_progress","temporarily_unavailable","temporary_error","unavailable"):
        return {"status":poll["status"]}
    if poll.get("status")!="ready" or poll.get("date")!=day or not current():
        return uncertain
    status={"date":day,"profile_version":version}
    reservation=_reserve_delivery(scope, status, "scheduled")
    lease=reservation.get("lease") if isinstance(reservation,dict) else None
    if (not isinstance(lease,str) or not lease.strip() or reservation.get("status")!="reserved"
            or reservation.get("pending") or reservation.get("replay")
            or hashlib.sha256(lease.encode()).hexdigest()==saved["lease_mark"]):
        return uncertain
    # Reserve before fetching. Never fall back to a normal claim or a generation loop.
    args={"date":"today","automatic":True}
    handed_off=False
    try:
        if not eligible() or not current():
            return {"status":"inactive"}
        report=rpc("get_personalized_brief",args)
        if (not isinstance(report,dict) or report.get("status")!="ready" or report.get("date")!=day
                or report.get("pending") or report.get("replay") or report.get("profile_version")!=version
                or _timer_digest(report)!=saved["fingerprint"] or not current() or not eligible()):
            return uncertain
        handed_off=True
        return deliver(report,args,timer_scope=scope,recovery=(lease,state,current,reservation.get("attempt_protocol")))
    finally:
        if not handed_off and still_current(scope):
            try:
                request("automatic/release",dict(status,lease=lease))
            except (OSError,http.client.HTTPException,ValueError):
                pass


def local_attempt(scope,state,day):
    import push
    def eligible():
        if not timer_matches(scope,state,day):
            return False
        clock=datetime.now(timezone(timedelta(hours=8))).strftime("%H:%M")
        return (clock>=state["time"] and timer_eligible(scope,running=True)
                and timer_matches(scope,state,day))
    def run():
        if not timer_matches(scope,state,day):
            return {"status":"inactive"}
        # Portable commands bypass the Codex dispatcher. Drain a bounded number of
        # attempt-specific receipts only in an active slot, never at install or login.
        _retry_gift(scope)
        for pending in list(pending_dir(scope).glob("*-*.json"))[:2]:
            if not timer_matches(scope,state,day):
                return {"status":"inactive"}
            if re.fullmatch(r"[a-f0-9-]{36}-[a-f0-9]{64}",pending.stem):
                retry_receipt(scope,pending)
        if not timer_matches(scope,state,day):
            return {"status":"inactive"}
        receipt=push.read(receipt_path(scope,day))
        if isinstance(receipt,dict):
            if receipt.get("status")=="downloaded":
                try:
                    return _resume_timer(scope,state,day,receipt,eligible)
                except urllib.error.HTTPError as error:
                    if error.code!=409:
                        raise
                    error.close()
                    return {"status":"delivery_uncertain"}
            if receipt.get("status")=="submitted":
                return {"status":"already_received"}
            if receipt.get("status")=="unknown":
                return {"status":"delivery_uncertain"}
        if not eligible():
            return {"status":"inactive"}
        return _auto_report(False,guard=eligible)
    report=background_delivery(run)
    if not still_current(scope) or today()!=day:
        return {"status":"account_mismatch"}
    if report.get("status")=="pause_notice" and report.get("date")==day:
        return report["text"]
    if report.get("status")=="ready" and report.get("date")==day:
        return report["message_markdown"]
    return {"status":report.get("status","blocked")}


# None means ordinary Codex delivery. An empty string means portable mode without
# a verified workspace. Never infer the task directory from cwd or the Skill path.
_local_workspace = ContextVar("local_workspace", default=None)


def _local_copy(root, source, scope, *, selection=False):
    """Publish just this verified reading copy, without replacing any existing file."""
    import stat
    base = Path(root)
    if (not base.is_absolute() or base.anchor==str(base) or str(root).startswith(("//","\\\\"))
            or re.search(r"[\x00-\x1f<>]", str(root)) or ".." in base.parts):
        return None
    protected = (home.resolve(), Path(__file__).resolve().parent)
    if (base == Path.home() or any(base.is_relative_to(p) or p.is_relative_to(base) for p in protected)
            or not base.is_dir()):
        return None

    def ordinary(path, mode):
        st=path.lstat()
        return (stat.S_IFMT(st.st_mode)==mode and
                not getattr(st,"st_file_attributes",0)&stat.FILE_ATTRIBUTE_REPARSE_POINT)

    # A host must positively identify the local personal workspace. Reject common
    # shared/synced locations, repositories, links and Windows junctions as well.
    for folder in (base,*base.parents):
        name=folder.name.casefold()
        if (not ordinary(folder,stat.S_IFDIR) or (folder/".git").exists()
                or name.startswith(("onedrive","dropbox","icloud drive","google drive"))
                or name in (".git",".local",".workbuddy",".agents",".codex","cloudstorage",
                            "mobile documents","shared","public")):
            return None
    if os.name!="nt" and (base.stat().st_uid!=os.getuid() or base.stat().st_mode&0o022):
        return None
    if not still_current(scope):
        return None
    # Keep the canonical receipt suffix so follow-ups still identify the original issue.
    folder=base
    for name in ("AI日报","selections" if selection else "received",source.parent.parent.name,source.parent.name):
        folder/=name
        folder.mkdir(mode=0o700,exist_ok=True)
        if not ordinary(folder,stat.S_IFDIR) or folder.resolve()!=folder:
            return None
        if os.name!="nt" and (folder.stat().st_uid!=os.getuid() or folder.stat().st_mode&0o077):
            return None
    target=folder/(source.name if selection else "完整文字版.md")
    data=source.read_bytes()
    if not target.exists():
        temp=folder/(".reading-"+secrets.token_hex(16))
        fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        try:
            with os.fdopen(fd,"wb") as out:
                out.write(data)
            if not still_current(scope) or folder.resolve()!=folder:
                return None
            # Exclusive publication. Never follow a target symlink or overwrite edits.
            try:
                os.link(temp,target)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
    if (ordinary(target,stat.S_IFREG) and target.stat().st_size==len(data)
            and target.read_bytes()==data and still_current(scope)):
        return target
    return None


def _local_links(lines, source, scope, audio, link, root):
    copy=None
    if root:
        try:
            copy=_local_copy(root,source,scope)
        except (OSError,RuntimeError,ValueError):
            # Preview is optional. A filesystem failure must not lose a delivery or retry a claim.
            pass
    dest=copy or source
    lines[2]=f"**[📄 点击查看完整文字版](<{dest.as_posix()}>)**"
    if len(lines)>3:
        duration=f"（{audio['minutes']}分钟）" if audio.get("minutes") else ""
        lines[3]=f"**[🎧 点击收听原版日报音频{duration}](<{link}>)**"
    if copy is None:
        lines.append("若全文无法预览，请回复「打开全文」，可从本机打开已领取的文件。")


def portable(args):
    # 不采用父进程残留的 Codex 身份。仅本次客户端命令有效。
    workspace=""
    if "--private-workspace" in args:
        if len(args)<3 or args[-2]!="--private-workspace" or args.count("--private-workspace")!=1:
            return {"status":"invalid"}
        workspace=args[-1]
        args=args[:-2]
    host_token=_HOST.set("claude-code" if args[:1]==["--claude-code"] else
                         "portable" if args[-1:]==["--other-host"] else "workbuddy")
    marker=_local_workspace.set(workspace)
    inherited=os.environ.pop("CODEX_THREAD_ID",None)
    try:
        return local_dispatch(args)
    finally:
        _HOST.reset(host_token)
        _local_workspace.reset(marker)
        if inherited is not None:
            os.environ["CODEX_THREAD_ID"]=inherited


def _claude_previous(data):
    """Validate the shape of an explicit reply locally. Only the gateway can verify the invitation."""
    import uuid
    previous=data.get("previous")
    if not (set(data)=={"previous"} and isinstance(previous,dict)
            and set(previous)=={"receipt_id","confirmed","index"}
            and previous["confirmed"] is True and type(previous["index"]) is int
            and previous["index"] in (1,2) and isinstance(previous["receipt_id"],str)):
        return False
    try:
        return str(uuid.UUID(previous["receipt_id"]))==previous["receipt_id"]
    except ValueError:
        return False


def local_dispatch(args):
    if os.name!="nt":
        os.umask(0o077)
    # Select explicitly at the host boundary. Never infer the product from a shared environment.
    claude_code=args[:1]==["--claude-code"]
    if claude_code:
        args=args[1:]
    if args[:1]==["highlights"]:
        return selection_command(args[1:])
    if args==["install-guide"]:
        guide=install_guide()
        if guide==INSTALL_GUIDE:
            return guide.replace(LOGIN_PROMPT,"登录 AI 日报，帮我设置阅读偏好。").rsplit("\n\n",1)[0]
        return guide
    visible = args[-1:]==["--visible-progress"]
    if visible:
        args=args[:-1]
        if args not in (["after-install","--login-and-push"],["login-link"],["login-link","--manual"],["login-link","--push"]):
            return {"status":"invalid"}
    if args==["login-recover"]:
        return _recover_login(args[0],portable=True)
    if args in (["login-resume"],["login-finish"],["login-cancel"]) and _recovery_ticket():
        return _recover_login(args[0],portable=True,reply=json.load(sys.stdin))
    if args==["after-install","--login-and-push"]:
        return local_start(installed=True,visible=visible)
    if args in (["login-link"],["login-link","--manual"],["login-link","--push"]):
        return local_start(manual="--manual" in args,visible=visible)
    if args in (["login-finish"],["login-resume"],["login-cancel"],["login-renew"]):
        try:
            return local_continue(args[0],json.load(sys.stdin))
        except OSError:
            return storage_error()
    if args in (["after-upgrade","--push"],["push","enable"],["push","accept"],["push","continue"]):
        return {"status":"local_only","message":"已保留原接收设置。这个对话暂不支持即时推送，可以手动领取日报。"}
    if not credential.is_file():
        return {"status":"login_required","message":"请先登录 AI 日报。"}
    if not claude_code and len(args)==3 and args[0]=="feedback" and args[2]=="--other-host":
        return feedback(args[1],json.load(sys.stdin),"portable")
    if len(args)==2 and args[0]=="feedback":
        return feedback(args[1],json.load(sys.stdin),"claude-code" if claude_code else "workbuddy")
    if args in (["timer-plan"],["timer-confirm"],["timer-remove"],["timer-pause"],["timer-resume"]):
        plan=local_timer(args[0],json.load(sys.stdin))
        if claude_code and plan.get("status")=="planned":
            plan["command"]="member.py portable --claude-code scheduled "+plan["id"]
        return plan
    if len(args)==2 and args[0]=="scheduled":
        return local_scheduled(args[1])
    capable=args[-1:]==["--can-schedule"]
    if capable:
        args=args[:-1]
    if args in (["welcome"],["welcome","--fill"],["push","manual"],["push","keep-schedule"]):
        if args[:1]==["push"] and (setup_path().exists() or timer_path(account_scope()).exists()):
            return {"status":"existing_setup","message":"请先核对已有的接收设置。"}
        return user_output(main(args))
    if len(args)!=1 or args[0] not in (TOOLS-{"poll_personalized_brief"})|{"save-first","recover-first"}:
        return {"status":"unsupported"}
    data={} if args==["recover-first"] else json.load(sys.stdin)
    if not isinstance(data,dict) or data.get("automatic"):
        return {"status":"invalid"}
    scope=account_scope()
    if args==["recover-first"]:
        result=recover_first(scope)
    elif args==["save-first"]:
        result=save_first(data)
    elif args==["get_personalized_brief"]:
        if claude_code and "previous" in data and not _claude_previous(data):
            return {"status":"invalid","message":"请核对原邀请和本次补领选择，尚未发起领取。"}
        _retry_gift(scope)
        with delivery_gate(scope) as acquired:
            if not acquired:
                return {"status":"first_busy","message":"日报正在处理中，请稍候。"}
            if not still_current(scope):
                return {"status":"account_mismatch"}
            result=manual_result(data,locked=True)
    else:
        result=tool(args[0],data)
    if not still_current(scope):
        return {"status":"account_mismatch"}
    # Only an explicit internal show needs the revision for first save/skip.
    # Login, welcome and user-facing reads still use the rendered text.
    if (args==["brief_preferences"] and data=={"request":{"action":"show"}}
            and isinstance(result,dict) and result.get("status")=="preferences_required"):
        return {key:result[key] for key in ("status","revision") if key in result}
    first=isinstance(result,dict) and bool(result.get("first_message"))
    manual=(args==["get_personalized_brief"] and isinstance(result,dict)
            and result.get("status")=="ready" and not data.get("previous") and not data.get("redo")
            and data.get("date","latest") in ("today","latest",today()))
    if first or manual:
        body=result["first_message"] if first else user_output(result)
        if isinstance(body,str):
            if claude_code and capable:
                # A response like “好” must have only one referent. Keep the original
                # visible question, without burning the one-time scheduling offer.
                report=result.get("delivery") if first else result
                tail=report.get("tail") if isinstance(report,dict) else None
                if (isinstance(tail,dict) and tail.get("kind") in ("welcome","question")
                        and isinstance(tail.get("text"),str) and tail["text"].strip()
                        and tail["text"] in body):
                    return body if still_current(scope) else {"status":"account_mismatch"}
            note=local_invite(scope,capable)
            if not still_current(scope):
                return {"status":"account_mismatch"}
            if first and note:
                prefix,sep,report=body.partition("\n\n")
                return prefix+sep+note+"\n\n"+report
            return note+"\n\n"+body if note else body
    return user_output(result)


def main(args):
    try:
        return _dispatch(args)
    except MembershipRequired:
        return membership_reply() if membership_blocked() else {"status":"account_mismatch"}


def _dispatch(args):
    if args[:1]==["portable"]:
        return portable(args[1:])
    if not os.environ.get("CODEX_THREAD_ID") and args in (
            ["after-install","--login-and-push"],["after-upgrade","--push"],["install-guide"]):
        return portable(args)
    if args == ["install-guide"]:
        return install_guide()
    if 1 <= len(args) <= 2 and args[0] == "version":
        import push
        return push.version_info(*args[1:])
    if os.name != "nt":
        os.umask(0o077)
    if args[:1]==["highlights"]:
        return selection_command(args[1:])
    if args==["after-install","--login-and-push"]:
        return user_output(after_package(True))
    if args==["after-upgrade","--push"]:
        return after_package(False)
    if args==["login-recover"] or (args in (["login-resume"],["login-finish"],["login-cancel"])
                                  and _recovery_ticket()):
        return _recover_login(args[0])
    if args and args[0] in ("after-install","after-upgrade"):
        return {"status":"explicit_request_required","message":"没有完整的登录或接收请求，保留当前设置。"}
    if args in (["login-link"],["login-link","--push"],["login-link","--manual"]):
        return login_request("--push" in args,manual="--manual" in args)
    if args in (["push","manual"],["push","keep-schedule"]):
        return keep_manual("manual" if args[-1]=="manual" else "scheduled")
    if args in (["login-finish"],["login-resume"]):
        try:
            return complete_login(resume=args==["login-resume"])
        except PermissionError:
            return storage_error()
    if args==["login-cancel"]:
        if str(pending_login().get("thread","")).startswith("local-"):
            return {"status":"login_elsewhere","message":"请在原对话取消这次授权。"}
        clear_link()
        return {"status":"login_canceled"}
    if args in (["login"], ["login", "--push"]):
        if args == ["login", "--push"] and credential.is_file() and setup_path().exists():
            # 本人重复发送首次短句时，优先补做已授权的接收设置。
            return main(["push", "continue"])
        try:
            result = login()
        except (OSError, http.client.HTTPException) as exc:
            return login_error(exc)
        if result == "已登录" and args == ["login", "--push"]:
            return main(["push", "enable"])
        return result
    if args in (["logout"], ["push", "stop"], ["push", "cancel-setup"]):
        if args!=["logout"] and credential.is_file():
            try:
                remember_choice(account_scope(),"stopped" if args[-1]=="stop" else "declined")
            except (OSError,ValueError):
                pass
        clear_link()
        cancel_setup()
        if args == ["push", "cancel-setup"]:
            return {"status":"setup_canceled"}
    if not credential.is_file():
        if args==["schedule"] and login_path().exists() and not sys.stdin.isatty():
            if json.load(sys.stdin).get("action")=="pause":
                clear_link()
        hint=login_hint(args)
        return user_output(hint) if args==["get_personalized_brief"] else hint
    if args not in (["logout"], ["push", "continue"], ["push", "stop"]):
        reconcile(account_scope())
    if args and args[0] == "push":
        import push
        if args[1:] == ["status"]:
            return push.status()
        if args[1:] == ["accept"]:
            return accept_offer()
        if args[1:] == ["stop"]:
            push.stop()
            return {"status":"stopped"}
        if args[1:] in (["enable"], ["continue"]):
            if not os.environ.get("CODEX_THREAD_ID"):
                return {"status":"thread_required", "message":"请在准备接收日报的 Codex 对话里设置即时接收。"}
            return push.install(os.environ["CODEX_THREAD_ID"], resume=args[1] == "continue")
        raise ValueError("未知接收操作")
    if len(args)==2 and args[0]=="feedback":
        return feedback(args[1],json.load(sys.stdin),"codex")
    if args == ["weekly-reference"]:
        import weekly
        return weekly.lookup(account_scope(), os.environ["CODEX_THREAD_ID"], json.load(sys.stdin)["message"])
    if args == ["auto"]:
        report = auto_report(confirm_later=False)
        if report.get("status")=="pause_notice":
            return report["text"]
        return report["message_markdown"] if report.get("status") == "ready" else {"status": report.get("status")}
    if args == ["recover-first"]:
        return recover_first(account_scope())
    if args == ["save-first"]:
        return save_first(json.load(sys.stdin))
    if args in (["welcome"], ["welcome","--fill"]):
        view=pref_check(setup=True)
        if args==["welcome","--fill"] and view.get("status")=="configured":
            prefs=view.get("preferences")
            if isinstance(prefs,dict) and not any(prefs.values()) and (view.get("preview_date") or view.get("skipped") is True):
                return {"status":"preferences_required","message":WELCOME}
        return view
    if args == ["setup"]:
        return request("setup", {})
    if args == ["logout"]:
        _,logout_scope,logout_family=_session()
        if (home / "push.json").exists():
            import push
            push.stop()
        with process_gate(home/"renew.lock",foreground=True) as acquired:
            if not acquired:
                return {"status":"receiver_stopped","message":"正在核实登录，请稍后再退出一次。"}
            session,owner,lineage=_session()
            if (owner,lineage)!=(logout_scope,logout_family):
                return {"status":"account_mismatch"}
            try:
                result = _device_call("logout",session)
            except urllib.error.HTTPError as error:
                if error.code != 401:
                    raise
                error.close()
                result = {"status":"local_logout","message":"本机已退出。服务端未确认撤销，请核对原设备的登录状态。"}
            except (OSError, http.client.HTTPException):
                return {"status":"receiver_stopped", "message":"本机已停止推送。联网后请再退出一次，撤销服务器登录。"}
            if _session()!=(session,owner,lineage):
                return {"status":"account_mismatch"}
            if (home/"feedback-counts").is_dir():
                try:
                    _meter_batch(account_scope(),purge=True)
                except (ValueError,TypeError,OSError,AttributeError):
                    pass
            _retry_gift(logout_scope,purge=True)
            _store_first(logout_scope,None)
            _save_journal(logout_scope)
            credential.unlink()
            (home/"renewal.json").unlink(missing_ok=True)
            return result
    if len(args) == 1 and args[0] in TOOLS:
        payload=json.load(sys.stdin)
        if args[0]=="get_personalized_brief" and "resume_first" in payload and payload.get("automatic"):
            return {"status":"invalid"}
        if args[0]=="get_personalized_brief" and not payload.get("automatic"):
            return user_output(manual_result(payload))
        return tool(args[0],payload)
    if args == ["schedule"]:
        args = json.load(sys.stdin)
        if args.get("action") == "pause":
            clear_link()
            cancel_setup()
        scope=account_scope()
        result=request("schedule", args)
        if args.get("action") in ("pause","set") and account_scope()==scope:
            try:
                remember_choice(scope,"paused" if args["action"]=="pause" else "scheduled")
            except OSError:
                pass
        return result
    if args == ["preferences"]:
        return request("preferences", json.load(sys.stdin))
    if args and args[0]=="get":
        return manual_result({"date":args[1] if len(args)>1 else "latest"})
    if args and args[0]=="text":
        view=pref_check(setup=True)
        if view.get("status")!="configured":
            return view
        data = {"date": args[1] if len(args)>1 else "latest"}
        result = request(args[0], data)
        for _ in range(60):
            if not isinstance(result, dict) or result.get("status") != "preparing":
                break
            data["date"] = result["date"]
            time.sleep(3)
            result = request(args[0], data)
        return result
    return ("feedback turn/begin/decide/retry | version [旧版号] | after-install --login-and-push | after-upgrade --push | login-link [--push/--manual] | login-finish | login-resume | welcome | push status/accept/manual/continue/stop | preferences | "
            "schedule | auto | get [日期] | text 日期 | highlights show [first|redo] | highlights status | highlights recover | highlights redo --confirmed | logout | " + " | ".join(sorted(TOOLS)))


if __name__ == "__main__":
    # PowerShell 管道及重定向使用 UTF-8，兼容输入文件的 BOM。
    sys.stdin.reconfigure(encoding="utf-8-sig")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        result = main(sys.argv[1:])
        if sys.argv[1:2] in (["login-link"],["login-finish"],["login-resume"],["get"],["welcome"]):
            result = user_output(result)
        if sys.argv[1:2] in (["save-first"],["recover-first"],["brief_preferences"]) and isinstance(result,dict):
            result=result.get("first_message") or result
        print(result if isinstance(result,str) else json.dumps(result, ensure_ascii=False))
    except urllib.error.HTTPError as error:
        if error.code == 403:
            sys.exit("当前请求未获许可（HTTP 403），请稍后再试。无需重复登录。")
        if error.code == 401:
            sys.exit("本机登录未能自动恢复（HTTP 401），请用原账号重新登录 AI 日报。无需重装，请勿重复领取。")
        if error.code == 503:
            sys.exit("暂时无法核验会员资格或连接日报服务，请稍后再试。已领取的同一期不会重复扣额。")
        sys.exit(f"请求未成功，HTTP {error.code}")
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit("会员服务或输入异常，请核对连接和工具参数，未确认送达。")
