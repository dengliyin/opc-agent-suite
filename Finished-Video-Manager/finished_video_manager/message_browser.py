"""TikTok Business Suite virtual conversation lists and verified private replies."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import re
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .comments import close_collection_page

URL = "https://www.tiktok.com/business-suite/messages"
DIRECT_URL = "https://www.tiktok.com/messages"
ROWS = '[data-e2e=dm-new-conversation-item][data-conv-id]'
EDITOR = '[data-e2e=dm-new-input-editor] [contenteditable=true]'
LIST = '[data-e2e=dm-new-conversation-list]'
UNREAD = LIST + ' input[type=checkbox]'
EMPTY = re.compile(r"^(No chats found|No (unread )?(messages|conversations)( yet)?|暂无消息|暂无未读消息)[.!]?$", re.I)
REQUEST_TITLE = re.compile(
    r"^(Message requests?|Yêu cầu tin nhắn|Permintaan (?:pesan|mesej)|Mga kahilingan sa mensahe|消息请求|私信请求)$", re.I)


def request_folder(frame):
    return frame.locator(LIST + ' [data-index] > [role=button]').filter(
        has=frame.get_by_text(REQUEST_TITLE))


def request_heading(frame):
    return frame.locator('[data-e2e=message-title],h1,h2').filter(has_text=REQUEST_TITLE).first


def wait_list(frame, *, initial=False):
    empty = frame.locator(LIST).get_by_text(EMPTY).first
    rows = frame.locator(ROWS).first
    folder = request_folder(frame)
    rows.or_(empty).or_(folder).first.wait_for(timeout=45000 if initial else 15000)
    # The requests shortcut can render before the first page of ordinary contacts.
    if initial and folder.is_visible() and not rows.count():
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        try:
            rows.or_(empty).first.wait_for(timeout=12000)
        except PlaywrightTimeout:
            if not folder.is_visible():
                raise
    return empty


class Stale(ValueError):
    """Recollect before offering this reply again."""


class UnavailableChat(ValueError):
    """A selected row lacks the identity or messages needed to create a thread."""


class IncompleteList(ValueError):
    """A transient list failure for which the same window can be checked once more."""


class InboxCloseError(RuntimeError):
    """The task's own tab, possibly redirected, could not be closed."""


def close_restored_inboxes(browser):
    """Clear inbox tabs restored by BitBrowser before the profile is closed."""
    if len(browser.contexts) != 1:
        raise ValueError("无法确定浏览器会话")
    context = browser.contexts[0]

    def is_inbox(page):
        url = urlsplit(page.url)
        return (url.scheme == "https" and url.netloc == "www.tiktok.com"
                and url.path.rstrip("/") in ("/messages", "/business-suite/messages"))

    for page in context.pages:
        if not is_inbox(page):
            continue
        for frame in page.frames:
            if frame.locator('[data-e2e=dm-new-input-editor] [contenteditable], textarea, input[type=file]').evaluate_all(
                """els => els.some(e => e.files?.length || (e.value || e.textContent || '').trim()
                    || e.querySelector('img,video'))"""
            ):
                raise ValueError("私信页有未发送的内容，已保留页面和窗口")
        if not is_inbox(page):
            raise ValueError("私信页面发生变化，已保留窗口")
        close_collection_page(page)
    if any(is_inbox(page) for page in context.pages):
        raise ValueError("仍有私信页未关闭，已保留窗口")


def check_url(page, allow_direct=False):
    url = page.url.split("?")[0].rstrip("/")
    if allow_direct and url == DIRECT_URL:
        return True
    if url != URL:
        raise ValueError("私信页已跳转，请检查登录状态及企业号权限")
    return False


def dismiss_welcome(page):
    # Acknowledge only the informational dialog for tools already granted.
    dialog = page.locator('[role=dialog]:visible')
    if dialog.count() != 1 or dialog.locator("input,a[href]").count():
        return False
    # A transient dialog may already have disappeared between render passes.
    text = " ".join(" ".join(dialog.all_inner_texts()).split())
    if not text.startswith("Naikkan level akun Anda Akun TikTok Anda kini memiliki akses alat lanjutan."):
        return False
    close = dialog.locator('button[aria-label="Close" i],button[aria-label="Tutup" i],button[class*="close" i]')
    if close.count() == 1 and not close.inner_text().strip():
        close.click()
        return True
    buttons = dialog.locator("button:visible").all_inner_texts()
    if [label.strip() for label in buttons if label.strip()] != ["Mulai"]:
        return False
    dialog.get_by_role("button", name="Mulai", exact=True).click()
    return True


def dismiss_overlay(frame):
    """Close inbox tips without accepting terms or changing notification settings."""
    modal = frame.locator('[role=dialog]:visible,[aria-modal=true]:visible,[class*="TUXModal-content"]:visible')
    close = modal.get_by_role("button", name=re.compile(
        r"^(close|not now|(?:maybe )?later|skip|dismiss|tutup|nanti(?: saja)?|lewati|mamaya|bỏ qua|đóng|để sau|关闭|跳过|暂不)$", re.I))
    if close.count() == 1 and close.is_visible():
        close.click(timeout=2500)
        return
    backdrop = frame.locator('[class*="TUXModal-backdrop"]:visible').last
    if backdrop.count() and backdrop.evaluate("""el => {
        const r=el.getBoundingClientRect();
        return document.elementFromPoint(r.left+8,r.top+8)===el;
    }"""):
        backdrop.click(position={"x": 8, "y": 8}, timeout=2500)


@contextmanager
def inbox(browser, *, allow_direct=False):
    from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout
    if len(browser.contexts) != 1:
        raise ValueError("无法确定浏览器会话")
    page = browser.contexts[0].new_page()
    try:
        page.set_default_timeout(6000)
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=35000)
        except PlaywrightTimeout as exc:
            raise ValueError("私信入口加载超时，请检查网络和登录状态") from exc
        welcomed = False
        returned = False
        for _ in range(220):
            # The first-use welcome can open registration. Never interact with its form.
            if welcomed and not returned and page.url.split("?")[0].rstrip("/") in (
                    "https://www.tiktok.com/business-suite/business-registration",
                    "https://www.tiktok.com/business-suite/business-registration/verify"):
                returned = True
                page.goto(URL, wait_until="domcontentloaded", timeout=35000)
            direct = check_url(page, allow_direct)
            if allow_direct and not direct and page.locator('[role=dialog]:visible').count():
                if not welcomed and dismiss_welcome(page):
                    welcomed = True
                    page.wait_for_timeout(500)
                    continue
                dismiss_overlay(page)
            frames = [page.main_frame] if direct else [
                f for f in page.frames if f.url.split("?")[0].rstrip("/") == DIRECT_URL]
            if len(frames) == 1 and frames[0].locator(LIST).is_visible():
                frame = frames[0]
                owner, handle = frame.evaluate("""() => {
                    const state = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__');
                    const user = JSON.parse(state?.textContent || '{}').__DEFAULT_SCOPE__?.['webapp.app-context']?.user;
                    return [String(user?.uid || ''), user?.uniqueId];
                }""")
                if not owner.isdecimal() or owner == "0" or not handle:
                    raise ValueError("无法确认私信页的登录账号")
                wait_list(frame, initial=True)
                check_url(page, direct)
                yield page, frame, owner, handle
                return
            page.wait_for_timeout(300)
        if direct:
            raise ValueError("普通私信页未加载会话列表，请检查登录状态和网络")
        raise ValueError("未找到企业号私信入口，请检查权限或首次使用提示")
    finally:
        for attempt in range(2):
            if page.is_closed():
                break
            try:
                close_collection_page(page)
                break
            except (Error, ValueError) as exc:
                if attempt and not page.is_closed():
                    raise InboxCloseError("未确认私信采集页关闭") from exc


# Time labels group consecutive bubbles. Parse them in the profile's time zone.
READ = r"""(older) => {
 const find=(el,k)=>el.querySelector('[data-e2e="'+k+'"]');
 const list=find(document,'dm-new-message-list'), header=find(document,'chat-uniqueid');
 if(!list||!header)return null;
 const rect=list.getBoundingClientRect(), rows=[];
 const lang=document.documentElement.lang.split('-')[0];
 const localized=['id','ms','fil','vi'].includes(lang);
 const months=localized?new Intl.DateTimeFormat(lang,{month:'long'}):null;
 let stamp=0;
 for(const el of list.querySelectorAll('[data-e2e=dm-new-time-separator],[data-e2e=dm-new-chat-item]')){
   if(el.dataset.e2e==='dm-new-time-separator'){
     let label=el.textContent.trim();
     const now=new Date();
     if(months){
       for(let i=0;i<12;i++){
         const d=new Date(2020,i,1);
         const month=months.format(d);
         if(label.split(' ').includes(month)){
           label=label.replace(month,d.toLocaleString('en-US',{month:'short'}));
           break;
         }
       }
       label=label.replace(/^(\d{1,2}) (?:tháng|thg) (.+?),? (\d{4})/i,(_,day,m,y)=>{
         const vn=['một','hai','ba','tư','năm','sáu','bảy','tám','chín','mười','mười một','mười hai'];
         const month=Number(m)||vn.indexOf(m.toLowerCase())+1;
         return month?y+'-'+month+'-'+day:'invalid';
       });
     }
     if(/^(Yesterday|Kemarin|Semalam|Hôm qua|Kahapon)/i.test(label))now.setDate(now.getDate()-1);
     const date=now.toDateString();
     const value=/^\d\d?:\d\d/.test(label)?date+' '+label:
       label.replace(/^(Today|Yesterday|Hari ini|Kemarin|Semalam|Hôm nay|Hôm qua|Ngayon|Kahapon)/i,date);
     stamp=Math.floor(Date.parse(value)/1000)||0;
     continue;
   }
   const avatar=find(el,'chat-avatar'), video=find(el,'dm-new-shared-video'), live=find(el,'dm-new-shared-live');
   const image=find(el,'dm-new-message-image')||find(el,'dm-new-image')||
     [...el.querySelectorAll('img')].find(i=>!i.closest('[data-e2e=chat-avatar]')&&i.width>50);
   const media=video||image, text=find(el,'dm-new-message-text');
   const src=media?.src||media?.querySelector('img')?.src;
   const content=(text?.innerText||el.innerText).trim();
   const type=live?'unsupported':video||content==='Shared a video'?'shared_video':image?'image':text&&!/message type isn.t supported/i.test(content)?'text':'unsupported';
   const x=avatar?.getBoundingClientRect();
   const center=x?(x.left+x.width/2-rect.left)/rect.width:0.5;
   const sender=center<0.35?'peer':center>0.65?'self':'';
   rows.push({bubble:el.closest('[data-index]')?.dataset.index,sender,msg_type:type,sent_at:stamp,
     content_text:live?'[分享直播]':media?(video?'Shared a video':'[图片]'):content||'[不支持的消息]',
     media_ref:src&&src.startsWith('https:')?new URL(src).pathname:''});
 }
 const pane=list.querySelector('[data-e2e=dm-new-chat-item]')?.closest('[data-index]')?.parentElement?.parentElement;
 if(!older && pane && pane.scrollHeight-pane.clientHeight-pane.scrollTop>4)return null;
 return {peer_handle:header.innerText.trim(),peer_name:find(document,'dm-new-chat-nickname')?.innerText.trim(),
   messages:rows,failed:!!list.querySelector('[data-e2e*=fail],[data-e2e*=retry]')};
}"""


def recent_turns(frame, chat):
    """Walk up large virtual bubbles and return to the bottom before accepting a snapshot."""
    rows = chat["messages"]
    if len(rows) >= 10:
        return rows
    pane = frame.locator('[data-e2e=dm-new-chat-item]').last.evaluate_handle(
        "e=>e.closest('[data-index]')?.parentElement?.parentElement")
    moved = False
    try:
        for _ in range(15):
            if len(rows) >= 10 or not pane.evaluate("p=>p && p.scrollTop>1"):
                break
            moved = True
            pane.evaluate("p=>p.scrollTop-=Math.max(1,p.clientHeight*0.8)")
            frame.page.wait_for_timeout(220)
            previous = frame.evaluate(READ, True)
            if not previous or previous["peer_handle"] != chat["peer_handle"]:
                raise ValueError("读取历史时会话发生变化")
            older = previous["messages"]
            overlap = next((i for i,m in enumerate(older) if m.get("bubble") == rows[0].get("bubble")), None)
            if overlap is None:
                raise ValueError("无法衔接历史气泡，请重新采集")
            rows = older[:overlap] + rows
    finally:
        if moved:
            pane.evaluate("p=>p.scrollTop=p.scrollHeight")
            frame.page.wait_for_timeout(350)
        pane.dispose()
    if moved:
        current = frame.evaluate(READ)
        if not current or current["peer_handle"] != chat["peer_handle"] or not current["messages"]:
            raise ValueError("读取历史时会话发生变化")
        latest = current["messages"][-1]
        # A video thumbnail can finish loading while scrolling through history.
        if not rows[-1]["media_ref"] and re.fullmatch(r"[0-9a-fA-F-]{36}", rows[-1].get("bubble") or ""):
            rows[-1]["media_ref"] = latest["media_ref"]
        if latest != rows[-1]:
            raise ValueError("读取历史时收到新消息，请重新采集")
    return rows


def read_chat(frame, cid, *, history=False):
    chat = frame.evaluate(READ)
    if not chat or not chat["messages"] or not re.fullmatch(r"@[\w.-]+", chat["peer_handle"]):
        raise ValueError("未确认会话顶部账号或最新气泡")
    if history:
        chat["messages"] = recent_turns(frame, chat)
    counts = Counter()
    for m in chat["messages"]:
        # The inbox uses a stable UUID even when identical messages share a minute.
        # CDN paths and the set of older, virtualized bubbles can change on reload.
        bubble = m.pop("bubble", "")
        if re.fullmatch(r"[0-9a-fA-F-]{36}", bubble or ""):
            key = json.dumps([cid, bubble, m["sender"], m["msg_type"], m["content_text"]])
        else:
            key = json.dumps(m, sort_keys=True)
        counts[key] += 1
        m["msg_hash"] = hashlib.sha256((key + str(counts[key])).encode()).hexdigest()
    chat["messages"] = chat["messages"][-10:]
    if any(not m["sender"] or not m["sent_at"] for m in chat["messages"]):
        raise ValueError("消息方向或时间不明，未完整采集")
    chat["conv_id"] = cid
    return chat


ROW_SUMMARIES = r"""els => els.map(e => {
    const unread = e.querySelector('[data-e2e*="unread"],[data-unread="true"]') ||
        e.dataset.unread === "true";
    const date = [...e.querySelectorAll('span')].find(s =>
        !s.closest('[data-e2e=dm-new-conversation-nickname]') &&
        /^\d{1,2}[./-]\d{1,2}[./-]\d{4}$/.test(s.innerText.trim()));
    const preview = [...e.querySelectorAll('p:not([data-e2e=dm-new-conversation-nickname])')].at(-1);
    return [e.dataset.convId || 'missing-' + e.closest('[data-index]')?.dataset.index,
            unread ? '' : date?.innerText.trim(), preview?.innerText.trim()];
})"""


def unchanged_row(previous, label, preview, zone, day_first, today):
    # Relative times and same-day previews cannot distinguish repeated messages.
    if not previous or previous["needs_sync"] or not label or not preview:
        return False
    when = datetime.fromtimestamp(previous["last_msg_at"], zone).date()
    if when >= today or when >= datetime.fromtimestamp(previous["checked_at"], zone).date():
        return False
    first, second, year = map(int, re.split(r"[./-]", label))
    month, day = (second, first) if day_first else (first, second)
    if (year, month, day) != (when.year, when.month, when.day):
        return False
    saved = previous["last_msg_preview"]
    if previous["last_msg_type"] == "unsupported":
        saved = saved.removeprefix("[").removesuffix("]").replace("’", "'")
        preview = preview.replace("’", "'")
    return saved == preview


def conversations(box, unread=False, *, requests=False, skipped=None, report=None, omit=None):
    page, frame, owner, _ = box
    toggle = frame.locator(UNREAD)
    if frame.locator(ROWS).count():
        frame.locator(ROWS).first.evaluate("""el=>{
          el.closest('[data-index]').parentElement.parentElement.scrollTop=0;
        }""")
        page.wait_for_timeout(350)
    empty = wait_list(frame)
    folder = request_folder(frame)
    if toggle.count() == 1 and toggle.is_visible():
        if toggle.is_checked() != unread:
            toggle.set_checked(unread)
            page.wait_for_timeout(1000)
        if toggle.is_checked() != unread:
            raise ValueError("无法确认未读筛选")
    elif unread:
        raise ValueError("无法确认未读筛选")
    seen = set()
    deadline = time.monotonic() + 600
    idle = 0
    while time.monotonic() < deadline:
        check_url(page, frame == page.main_frame)
        visible = (requests or report is not None) and folder.is_visible()
        if visible and report is not None:
            report["requests_found"] = True
        if requests and visible:
            dismiss_overlay(page)
            if frame != page.main_frame:
                dismiss_overlay(frame)
            label = folder.inner_text()
            folder.click(timeout=15000)
            # The standalone inbox places its request heading outside the list.
            folder.wait_for(state="hidden", timeout=15000)
            request_heading(frame).wait_for(timeout=15000)
            frame.locator(ROWS).first.or_(empty).first.wait_for(timeout=15000)
            # Include skipped non-DM rows when comparing with the displayed folder size.
            count = yield from conversations(box, skipped=skipped, omit=omit)
            expected = max(map(int, re.findall(r"\d+", label)), default=0)
            if count < expected:
                raise IncompleteList(f"消息请求只读取到 {count} 个，列表显示 {expected} 个")
            return
        rows = frame.locator(ROWS)
        if omit and not requests:
            summaries = rows.evaluate_all(ROW_SUMMARIES)
            ids = [cid for cid, _, _ in summaries]
            for cid, label, preview in summaries:
                if cid not in seen and omit(cid, label, preview):
                    seen.add(cid)
                    idle = 0
        else:
            ids = rows.evaluate_all("""els=>els.map(e=>e.dataset.convId ||
                'missing-' + e.closest('[data-index]')?.dataset.index)""")
        if not ids:
            if empty.is_visible() or folder.is_visible():
                if requests and report and report.get("requests_found"):
                    raise IncompleteList("复查时未找到消息请求入口")
                return len(seen)
            if unread and report is not None and toggle.is_checked():
                # Some localized empty states have no identifiable label. Restore
                # the main list so we can verify it instead of assuming zero unread.
                toggle.set_checked(False)
                page.wait_for_timeout(1000)
                wait_list(frame)
                report["unread_fallback"] = True
                return len(seen)
            raise IncompleteList("无法确认列表为空，请检查加载状态")
        cid = next((c for c in ids if c not in seen), None)
        if cid and not requests:
            # A full inbox can take longer than ten minutes even while making progress.
            if skipped is not None:
                deadline = time.monotonic() + 600
            if skipped is not None and cid.startswith("missing-"):
                skipped[cid] = "缺少会话编号"
                seen.add(cid)
                continue
            # A standalone numeric thread ID does not identify two DM participants.
            if skipped is not None and re.fullmatch(r"[0-9]{19}", cid):
                skipped[cid] = "非一对一会话编号"
                seen.add(cid)
                continue
            if not re.fullmatch(r"[0-9:]+", cid) or owner not in cid.split(":")[-2:]:
                raise ValueError("会话编号与当前登录账号不符")
            seen.add(cid)
            idle = 0
            yield cid
            continue
        bottom = rows.last.evaluate("""el=>{
          const pane=el.closest('[data-index]').parentElement.parentElement;
          if(pane.scrollTop+pane.clientHeight>=pane.scrollHeight-2)return true;
          pane.scrollTop+=Math.max(1,pane.clientHeight*0.75);return false;
        }""")
        page.wait_for_timeout(550)
        idle += 1
        if bottom and (requests or idle >= 4):
            if requests and folder.is_visible():
                continue
            if requests and report and report.get("requests_found"):
                raise IncompleteList("复查时未找到消息请求入口")
            return len(seen)
        if not requests and idle > 12:
            break
    raise IncompleteList("列表滚动超时，未完成采集")


def select(box, cid, unread=False, *, history=False):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    page, frame, _, _ = box
    if history:
        check_url(page, frame == page.main_frame)
        dismiss_overlay(page)
        if frame != page.main_frame:
            dismiss_overlay(frame)
    row = frame.locator(ROWS + f'[data-conv-id="{cid}"]')
    # The first paint contains empty nickname placeholders before profile data arrives.
    nickname = row.locator('[data-e2e=dm-new-conversation-nickname]').filter(has_text=re.compile(r"\S"))
    if history and not nickname.count():
        try:
            nickname.wait_for(timeout=2500)
        except PlaywrightTimeout:
            pass  # Recheck the selected row after its chat loads.
    name = nickname.inner_text().strip() if not history or nickname.count() else ""
    previous = frame.locator('[data-e2e=dm-new-chat-item]').last
    old = previous.element_handle() if previous.count() and row.get_attribute("aria-selected") != "true" else None
    row.click(timeout=15000 if history else 6000)
    if old:
        frame.wait_for_function("el=>!el.isConnected", arg=old, timeout=6500)
    try:
        frame.locator('[data-e2e=dm-new-chat-item]').last.wait_for(timeout=10000 if history else 6000)
    except PlaywrightTimeout:
        check_url(page, frame == page.main_frame)
        header = frame.locator('[data-e2e=chat-uniqueid]')
        if history and frame.locator('[data-e2e=dm-new-message-list]').count():
            selected = row.count() and row.get_attribute("aria-selected") == "true"
            if selected and (not header.count() or not re.fullmatch(r"@[\w.-]+", header.inner_text().strip())):
                raise UnavailableChat("缺少有效 @handle") from None
            if selected:
                raise UnavailableChat("未加载消息气泡") from None
        raise
    page.wait_for_timeout(650)
    check_url(page, frame == page.main_frame)
    if not unread and row.get_attribute("aria-selected") != "true":
        raise ValueError("当前会话未选中")
    if history and not name:
        if not unread and nickname.count():
            name = nickname.inner_text().strip()
        else:
            raise UnavailableChat("缺少可核对的列表昵称")
    try:
        chat = read_chat(frame, cid, history=history)
    except ValueError:
        if not history:
            raise
        # Media and older bubbles sometimes finish loading during the first scroll.
        page.wait_for_timeout(1000)
        check_url(page, frame == page.main_frame)
        header = frame.locator('[data-e2e=chat-uniqueid]')
        if not unread and row.get_attribute("aria-selected") == "true" and (
                not header.count() or not re.fullmatch(r"@[\w.-]+", header.inner_text().strip())):
            raise UnavailableChat("缺少有效 @handle") from None
        chat = read_chat(frame, cid, history=True)
    if chat.get("peer_name") != name:
        raise ValueError("会话标题与列表不一致")
    return chat


def inbox_rows(box, known, skipped, report, unchanged, targets=()):
    """Inspect the main inbox and the separate request folder without opening old chats."""
    _, frame, owner, _ = box
    if known:
        tz, lang = frame.evaluate("() => [Intl.DateTimeFormat().resolvedOptions().timeZone, document.documentElement.lang]")
        zone = ZoneInfo(tz)
        today = datetime.now(zone).date()
        day_first = lang.lower().startswith(("vi", "id", "ms", "en-gb"))

    def omit(cid, label, preview):
        if cid in targets or owner not in cid.split(":")[-2:]:
            return False
        if unchanged_row(known.get(cid), label, preview, zone, day_first, today):
            unchanged.add(cid)
            return True
        return False

    # Never rely on an account-wide checkpoint. One missing nickname can keep
    # it at zero even after hundreds of other conversations have been verified.
    use_filter = bool(known or targets) and frame.locator(UNREAD).is_visible()
    if use_filter:
        if targets:
            for cid in conversations(box, skipped=skipped, report=report):
                if cid in targets:
                    yield cid, False, False
        for cid in conversations(box, True, skipped=skipped, report=report):
            yield cid, True, False
    check = omit if known else None
    if not use_filter or report.get("unread_fallback"):
        for cid in conversations(box, skipped=skipped, report=report, omit=check):
            yield cid, False, False
            if report.get("early_stop"):
                break
        # The unfiltered traversal already looked for the shortcut on every screen.
        if not report.get("early_stop") and not report.get("requests_found"):
            return
    for cid in conversations(box, requests=True, skipped=skipped, report=report, omit=check):
        yield cid, False, True


def collect(browser, path, profile, full, *, scheduled=False):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from . import messages

    started = int(time.time())
    result = dict(received=0, added=0, requests=0, complete=False, traversed=False, browser_closed=False)
    seen = set()
    unchanged = set()
    account = None
    skipped = {}

    def scan(box):
        nonlocal account
        page, frame, owner, handle = box
        direct = frame == page.main_frame
        parts = profile["name"].split("-", 4)
        if direct and len(parts) != 5:
            raise ValueError("普通私信页无法核对窗口绑定账号")
        if len(parts) == 5 and parts[4].strip().lstrip("@").lower() != handle.lower():
            raise ValueError("私信登录账号与比特窗口绑定账号不符")
        if account is not None and account != (owner, handle):
            raise ValueError("复查时登录账号发生变化")
        account = owner, handle
        result["entry"] = "direct" if direct else "business"
        since = messages.bind(path, profile, owner, handle)
        known = {} if full else messages.collected_threads(path, owner)
        # The list shell appears before the business-only controls.
        for _ in range(0 if not known or direct else 30):
            if frame.locator(UNREAD).is_visible():
                break
            page.wait_for_timeout(300)
        for cid, filtered, request_list in inbox_rows(box, known, skipped, result, unchanged):
            if cid in seen:
                continue
            try:
                chat = select(box, cid, filtered, history=True)
            except UnavailableChat as exc:
                skipped[cid] = str(exc)
                continue
            result["added"] += messages.save(path, owner, handle, chat)
            skipped.pop(cid, None)
            seen.add(cid)
            result["requests"] += int(request_list)
            result["received"] += 1
            last = chat["messages"][-1]
            if (not (full or filtered or request_list) and last["sender"] == "self"
                    and last["sent_at"] <= since):
                result["early_stop"] = True
        check_url(page, direct)

    # A stale request badge or transient render timeout gets one fresh tab in the
    # same profile. Do not reopen confirmed chats or retry identity/entry errors.
    for attempt in range(2 if scheduled else 1):
        try:
            with inbox(browser, allow_direct=True) as box:
                scan(box)
        except InboxCloseError:
            raise
        except Exception as exc:
            if scheduled and not attempt and isinstance(exc, (IncompleteList, PlaywrightTimeout)):
                result["retry_reason"] = str(exc).partition("\n")[0][:160] or "列表加载超时"
                continue
            if account is None:
                raise
            result.update(skipped=len(skipped), unchanged=len(unchanged - seen),
                          error=f"已读取 {result['received']}，{str(exc)[:240]}")
            return result
        break
    result.update(traversed=True, skipped=len(skipped), unchanged=len(unchanged - seen))
    if skipped:
        reasons = "，".join(f"{reason} {count} 个" for reason, count in Counter(skipped.values()).items())
        result["error"] = f"已遍历列表，跳过未核实会话（{reasons}）"
    else:
        with messages.database(path) as db:
            db.execute("UPDATE dm_accounts SET complete=1,checkpoint=?,synced_at=? WHERE owner=?",
                       (started, int(time.time()), account[0]))
        result["complete"] = True
    return result


def recheck(browser, group, on_chat, active, known=None):
    """Check the verified account without advancing the daily collection checkpoint."""
    targets = {t["conv_id"]: t["peer_handle"] for t in group}
    checked, skipped, report = set(), {}, {}

    def record(cid, chat):
        if cid in targets and chat["peer_handle"] != targets[cid]:
            raise ValueError("复查时目标 @handle 不一致")
        if chat["failed"]:
            skipped[cid] = "存在发送失败气泡"
            return
        on_chat(chat)
        checked.add(cid)
        skipped.pop(cid, None)

    # A replied request can move to the main list. Load it again in the same profile.
    with inbox(browser, allow_direct=True) as box:
        page, frame, owner, handle = box
        if active[2:] != box[2:] or any((owner, handle) != (t["account_id"], t["handle"]) for t in group):
            raise ValueError("复查时登录账号不一致")
        for cid, unread, _ in inbox_rows(box, known, skipped, report, set(), targets):
            try:
                chat = select(box, cid, unread, history=True)
            except UnavailableChat as exc:
                skipped[cid] = str(exc)
                continue
            check_url(page, frame == page.main_frame)
            record(cid, chat)
        check_url(page, frame == page.main_frame)
    # The send tab may have marked a late response read while we scanned requests.
    page, frame, _, _ = active
    check_url(page, frame == page.main_frame)
    selected = frame.locator(ROWS + '[aria-selected=true]')
    if selected.count() == 1:
        cid = selected.get_attribute("data-conv-id")
        if cid in targets:
            chat = read_chat(frame, cid, history=True)
            check_url(page, frame == page.main_frame)
            if selected.get_attribute("data-conv-id") != cid:
                raise ValueError("复查时当前会话发生变化")
            record(cid, chat)
    return len((targets.keys() - checked) | skipped.keys())


def send(box, item, mark):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    page, frame, owner, handle = box
    check_url(page)
    if owner != item["account_id"] or handle != item["handle"]:
        raise ValueError("登录账号不一致")
    cid = item["conv_id"]
    if not re.fullmatch(r"[0-9:]+", cid) or ":" not in cid or owner not in cid.split(":")[-2:]:
        raise ValueError("会话编号与当前登录账号不符")
    dismiss_overlay(page)
    if frame != page.main_frame:
        dismiss_overlay(frame)
    for requests in (False, True):
        if cid in conversations(box, requests=requests, skipped={}):
            chat = select(box, cid)
            break
    else:
        raise Stale("主列表和消息请求中没有找到目标会话，请重新采集")
    if chat["peer_handle"] != item["peer_handle"]:
        raise ValueError("顶部 @handle 不一致，未发送")
    field = frame.locator(EDITOR)
    # TikTok can render the conversation and an empty editor shell well before
    # the editable field. Wait only before typing, never retry a submission.
    try:
        field.first.wait_for(state="visible", timeout=20000)
    except PlaywrightTimeout:
        check_url(page)
        if frame.locator('[data-e2e=dm-new-input-editor]:empty').count():
            raise ValueError("已找到输入框容器，等待 20 秒仍未加载编辑区，未发送") from None
        raise ValueError("等待 20 秒仍无可用输入框，未发送，请检查消息请求、隐私限制或网络") from None
    if (field.count() != 1 or not field.is_visible() or not field.is_editable()
            or field.get_attribute("aria-disabled") == "true"):
        raise ValueError("输入框不可用，请检查拉黑及隐私限制")
    if field.inner_text().strip():
        raise ValueError("输入框已有内容，未覆盖")
    check_url(page)
    if (frame.locator(ROWS+'[aria-selected=true]').get_attribute("data-conv-id") != cid
            or read_chat(frame, cid) != chat):
        raise Stale("等待输入框期间会话变化，请重新采集")
    if chat["messages"][-1]["sender"] != "peer" or chat["messages"][-1]["msg_hash"] != json.loads(item["snapshot"])[-1]:
        raise Stale("最新消息变化，请重新采集")
    field.focus()
    page.keyboard.insert_text(item["draft_reply"])
    check_url(page)
    if (read_chat(frame, cid) != chat or field.inner_text().strip() != item["draft_reply"]
            or not field.is_editable() or not field.evaluate("e=>e===document.activeElement")
            or frame.locator(ROWS+'[aria-selected=true]').get_attribute("data-conv-id") != cid):
        raise Stale("会话或输入框发生变化，请重新采集")
    mark()
    check_url(page)
    if (read_chat(frame, cid) != chat or not field.evaluate("e=>e===document.activeElement")
            or not field.is_editable() or field.inner_text().strip() != item["draft_reply"]):
        raise Stale("提交前会话变化，请核实")
    field.press("Enter")
    # A customer can reply before either receipt check. The new outgoing bubble
    # must still immediately follow the verified question and survive both reads.
    prior = json.loads(item["snapshot"])

    def receipt(current):
        rows = current["messages"]
        if current["peer_handle"] != item["peer_handle"] or current["failed"] or field.inner_text().strip():
            return None
        for index, row in enumerate(rows[1:], 1):
            if (rows[index-1]["msg_hash"] == prior[-1] and row["sender"] == "self"
                    and row["content_text"] == item["draft_reply"] and row["msg_hash"] not in prior
                    and all(m["sender"] == "peer" for m in rows[index+1:])):
                return row
        return None

    for _ in range(25):
        page.wait_for_timeout(400)
        check_url(page)
        current = read_chat(frame, cid)
        if current["peer_handle"] != item["peer_handle"] or current["failed"]:
            break
        sent = receipt(current)
        if sent:
            page.wait_for_timeout(900)
            check_url(page)
            confirmed = read_chat(frame, cid)
            if receipt(confirmed) == sent:
                return confirmed
            break
    raise Stale("未确认新气泡，请人工核对，勿重发")
