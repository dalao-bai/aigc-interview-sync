#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把上游 GitHub 仓库的 Markdown 增量同步到飞书知识库。

环境变量：
  FEISHU_APP_ID / FEISHU_APP_SECRET  企业自建应用凭证（用 tenant_access_token）
  GITHUB_TOKEN                       读上游仓库，Actions 自动注入即可

配置在 manifest.json，同步状态写在 state.json（由 workflow 提交回仓库）。
"""

import fnmatch
import json
import os
import posixpath
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

import requests

API = "https://open.feishu.cn/open-apis"
GH_API = "https://api.github.com"
CST = timezone(timedelta(hours=8))

MANIFEST = json.load(open("manifest.json", encoding="utf-8"))
STATE_PATH = "state.json"
BLOCK_BATCH = 50  # 实测 100 会报 field validation failed


def log(msg):
    print(msg, flush=True)


# ---------- 上游读取 ----------

def gh_headers():
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        h["Authorization"] = "Bearer " + token
    return h


def upstream_tree():
    repo = MANIFEST["upstream"]["repo"]
    branch = MANIFEST["upstream"]["branch"]
    r = requests.get(f"{GH_API}/repos/{repo}/git/trees/{branch}?recursive=1",
                     headers=gh_headers(), timeout=60)
    r.raise_for_status()
    data = r.json()
    if data.get("truncated"):
        log("!! 上游文件树被截断，结果可能不完整")
    return data["tree"]


def select_files(tree):
    dirs = set(MANIFEST["dirs"])
    only = os.environ.get("SYNC_ONLY", "").strip()
    if only:  # 首次全量同步建议分批：SYNC_ONLY="大模型基础,AI Agent基础"
        dirs &= {d.strip() for d in only.split(",") if d.strip()}
    excludes = MANIFEST.get("exclude_globs", [])
    out = []
    for item in tree:
        path = item["path"]
        if item.get("type") != "blob" or not path.endswith(".md"):
            continue
        if path.split("/")[0] not in dirs:
            continue
        if any(fnmatch.fnmatch(path, pat) for pat in excludes):
            continue
        out.append({"path": path, "sha": item["sha"]})
    return sorted(out, key=lambda x: x["path"])


def fetch_raw(path):
    repo = MANIFEST["upstream"]["repo"]
    branch = MANIFEST["upstream"]["branch"]
    url = f"https://raw.githubusercontent.com/{repo}/{branch}/" + requests.utils.quote(path)
    for attempt in range(3):
        r = requests.get(url, timeout=60)
        if r.status_code == 200:
            return r.text
        time.sleep(2 * (attempt + 1))
    r.raise_for_status()


# ---------- 内容改写 ----------

IMG_MD = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(\s+\"[^\"]*\")?\)")
IMG_TAG = re.compile(r"<img\b[^>]*>", re.I)
SRC_ATTR = re.compile(r"src=[\"']([^\"']+)[\"']", re.I)
ALT_ATTR = re.compile(r"alt=[\"']([^\"']*)[\"']", re.I)
REL_LINK = re.compile(r"\]\((?!https?://|mailto:|#)([^)\s]+)(\s+\"[^\"]*\")?\)")
BLOCK_FORMULA = re.compile(r"\\\[(.+?)\\\]", re.S)
INLINE_FORMULA = re.compile(r"\\\((.+?)\\\)", re.S)
FENCE = re.compile(r"^\s{0,3}(```|~~~)")
EMPTY_ANCHOR = re.compile(r"<a\s+(?:id|name)=[\"'][^\"']*[\"']\s*>\s*</a>", re.I)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
INLINE_CODE = re.compile(r"`[^`\n]*`")
LINK_CLOSE = re.compile(r"\]\((https?://[^)\s]+)\)")
SIZE_CACHE = {}


def fix_emphasis(text):
    """CommonMark 里 **文字 ** 和 ** 文字** 不算粗体，会留下字面星号。

    把紧贴标记的空格挪到标记外面；行内代码先保护起来，避免误伤 `**kwargs` 这类内容。
    """
    codes = []

    def save(m):
        codes.append(m.group(0))
        return f"\x00{len(codes) - 1}\x00"

    text = INLINE_CODE.sub(save, text)
    text = re.sub(r"\*\*(\S[^*\n]*?)[ \t]+\*\*", r"**\1** ", text)
    text = re.sub(r"\*\*[ \t]+([^*\n]*?\S)\*\*", r"**\1**", text)
    text = re.sub(r"(?<!\*)\*(\S[^*\n]*?)[ \t]+\*(?!\*)", r"*\1* ", text)
    text = re.sub(r"(?<!\*)\*[ \t]+([^*\n]*?\S)\*(?!\*)", r"*\1*", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], text)


def fix_broken_links(line):
    """上游个别表格单元格里链接缺左括号：文字](url) → [文字](url)。"""
    out, pos = [], 0
    for m in LINK_CLOSE.finditer(line):
        head = line[:m.start()]
        if head.count("[") > head.count("]"):
            continue  # 正常链接
        start = max(head.rfind("|"), -1) + 1
        label = head[start:].strip()
        if not label or "[" in label or "]" in label:
            continue
        out.append(line[pos:start])
        out.append(f"[{label}]({m.group(1)})")
        pos = m.end()
    out.append(line[pos:])
    return "".join(out)


def image_paths(md, path):
    """这篇文档引用到的仓库内图片路径（用于增量判断图片是否变了）。"""
    out = set()
    for is_code, text in split_fences(md):
        if is_code:
            continue
        for m in IMG_MD.finditer(text):
            t = m.group(2)
            if not t.startswith(("http://", "https://")):
                out.add(posixpath.normpath(posixpath.join(posixpath.dirname(path), t.split("#")[0])))
        for m in IMG_TAG.finditer(text):
            sm = SRC_ATTR.search(m.group(0))
            if not sm:
                continue
            t = sm.group(1)
            if not t.startswith(("http://", "https://")):
                out.add(posixpath.normpath(posixpath.join(posixpath.dirname(path), t.split("#")[0])))
    return sorted(out)


def split_fences(md):
    """按围栏代码块切段，返回 [(是否代码段, 文本)]，代码段原样保留。"""
    segs, buf, in_code = [], [], False
    for line in md.split("\n"):
        if FENCE.match(line):
            if not in_code:
                if buf:
                    segs.append((False, "\n".join(buf)))
                    buf = []
                in_code = True
                buf = [line]
                continue
            buf.append(line)
            segs.append((True, "\n".join(buf)))
            buf, in_code = [], False
            continue
        buf.append(line)
    if buf:
        segs.append((in_code, "\n".join(buf)))
    return segs


def raw_url(path, target):
    repo = MANIFEST["upstream"]["repo"]
    branch = MANIFEST["upstream"]["branch"]
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target.split("#")[0]))
    return f"https://raw.githubusercontent.com/{repo}/{branch}/" + requests.utils.quote(resolved)


def image_ok(url):
    """太大的图或 404 的图不插图片块，改成文字链接，避免文档里留空图。"""
    if url in SIZE_CACHE:
        return SIZE_CACHE[url]
    limit = MANIFEST.get("images", {}).get("max_mb", 10) * 1024 * 1024
    ok = False
    try:
        r = requests.head(url, timeout=30, allow_redirects=True)
        size = int(r.headers.get("content-length", 0))
        ok = r.status_code == 200 and 0 < size <= limit
    except Exception:
        ok = False
    SIZE_CACHE[url] = ok
    return ok


BROKEN_IMG = re.compile(r"!\[[^\]]*\]\([^)\n]*\n[^)]*\)")


def join_broken_images(text):
    """上游有个别图片路径被换行截断，先把路径里的换行去掉。"""
    return BROKEN_IMG.sub(lambda m: m.group(0).replace("\n", ""), text)


def rewrite_images(text, path):
    if not MANIFEST.get("images", {}).get("enabled", True):
        return IMG_MD.sub("", IMG_TAG.sub("", text))

    def resolve(target):
        return target if target.startswith(("http://", "https://")) else raw_url(path, target)

    def md_repl(m):
        alt, target = m.group(1), m.group(2)
        url = resolve(target)
        if image_ok(url):
            return f"![{alt}]({url})"
        return f"[图片未同步：{alt or target}]({url})"

    def html_repl(m):
        tag = m.group(0)
        sm = SRC_ATTR.search(tag)
        if not sm:
            return tag
        target = sm.group(1)
        am = ALT_ATTR.search(tag)
        alt = am.group(1) if am else ""
        url = resolve(target)
        if image_ok(url):
            return f'<img src="{url}" alt="{alt}">'
        # 图不存在或太大：整段换成文字链接，避免留下空图片块
        return f"[图片未同步：{alt or target}]({url})"

    return IMG_TAG.sub(html_repl, IMG_MD.sub(md_repl, text))


def normalize_formulas(text):
    text = BLOCK_FORMULA.sub(lambda m: f"$$\n{m.group(1).strip()}\n$$", text)
    return INLINE_FORMULA.sub(lambda m: f"${m.group(1).strip()}$", text)


def rewrite_links(text, path):
    repo = MANIFEST["upstream"]["repo"]
    branch = MANIFEST["upstream"]["branch"]
    base = posixpath.dirname(path)

    def repl(m):
        target = m.group(1)
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1]
        anchor = ""
        if "#" in target:
            target, anchor = target.split("#", 1)
            anchor = "#" + anchor
        if not target:
            return m.group(0)
        resolved = posixpath.normpath(posixpath.join(base, target))
        return f"](https://github.com/{repo}/blob/{branch}/{resolved}{anchor})"

    return REL_LINK.sub(repl, text)


def transform(md, path):
    """图片转成可下载的绝对地址、仓库内相对链接转 GitHub 链接，代码块内容不动。

    注意：不能删空行——Markdown 靠空行分段，删掉会导致表格、标题、代码块全部粘连。
    """
    out = []
    for is_code, text in split_fences(md):
        if is_code:
            out.append(text)
            continue
        # 空锚点会被转成空白段落，先删掉；注释同理
        text = EMPTY_ANCHOR.sub("", HTML_COMMENT.sub("", text))
        text = join_broken_images(text)
        text = fix_emphasis(text)
        text = "\n".join(fix_broken_links(l) for l in text.split("\n"))
        text = rewrite_images(text, path)
        text = normalize_formulas(text)
        text = rewrite_links(text, path)
        out.append(text)

    repo = MANIFEST["upstream"]["repo"]
    branch = MANIFEST["upstream"]["branch"]
    now = datetime.now(CST).strftime("%Y-%m-%d %H:%M")
    notice = (f"> 本文自动同步自 [{repo}](https://github.com/{repo}/blob/{branch}/{path})，"
              f"最后同步 {now}。内容由脚本覆盖更新，请勿直接编辑。\n\n")
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip("\n")
    return notice + body


# ---------- 飞书 ----------

class Feishu:
    def __init__(self, app_id, app_secret):
        self.app_id = app_id
        self.app_secret = app_secret
        self.token = None
        self.token_exp = 0
        self.session = requests.Session()
        self._lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._interval = 1.0 / float(os.environ.get("SYNC_RPS", "5"))
        self._next_slot = 0.0
        self._children = {}   # parent_token -> {title: node}
        self.fresh = set()    # 本次运行新建的节点，文档是空的，不用清
        self._img_failed = {}  # 上传失败的图片块 -> 原图地址

    def _refresh(self):
        r = self.session.post(f"{API}/auth/v3/tenant_access_token/internal",
                              json={"app_id": self.app_id, "app_secret": self.app_secret},
                              timeout=30)
        r.raise_for_status()
        body = r.json()
        if body.get("code") != 0:
            raise RuntimeError(f"取 token 失败: {body}")
        self.token = body["tenant_access_token"]
        self.token_exp = time.time() + body.get("expire", 7200) - 300

    def _throttle(self):
        """全局限速：所有线程共用一个发车间隔，避免撞频率限制。"""
        with self._rate_lock:
            now = time.time()
            wait = self._next_slot - now
            if wait > 0:
                time.sleep(wait)
            self._next_slot = max(time.time(), self._next_slot) + self._interval

    def call(self, method, path, **kw):
        for attempt in range(6):
            if not self.token or time.time() > self.token_exp:
                self._refresh()
            self._throttle()
            headers = {"Authorization": "Bearer " + self.token}
            headers.update(kw.pop("headers", {}))
            r = self.session.request(method, API + path, headers=headers, timeout=60, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            body = r.json() if r.content else {}
            code = body.get("code")
            if code in (99991663, 99991664, 99991668):  # token 失效
                self.token = None
                continue
            if code == 99991400:  # 频率限制，退避重试
                time.sleep(3 * (attempt + 1))
                continue
            if code != 0:
                raise RuntimeError(f"{method} {path} 失败: {code} {body.get('msg')}")
            return body.get("data", {})
        raise RuntimeError(f"{method} {path} 重试超限")

    # --- wiki 节点 ---

    def list_nodes(self, space_id, parent_token=""):
        items, page = [], None
        while True:
            params = {"page_size": 50}
            if parent_token:
                params["parent_node_token"] = parent_token
            if page:
                params["page_token"] = page
            data = self.call("GET", f"/wiki/v2/spaces/{space_id}/nodes", params=params)
            items.extend(data.get("items", []))
            if not data.get("has_more"):
                return items
            page = data.get("page_token")

    def ensure_node(self, space_id, parent_token, title):
        with self._lock:  # 节点查找/创建串行化，避免并发重复建
            listing = self._children.get(parent_token)
            if listing is None:  # 每个父节点只列一次，避免每篇文档都翻一遍
                listing = {n.get("title"): n for n in self.list_nodes(space_id, parent_token)}
                self._children[parent_token] = listing
            node = listing.get(title)
            if node is None:
                data = self.call("POST", f"/wiki/v2/spaces/{space_id}/nodes",
                                 json={"obj_type": "docx", "node_type": "origin",
                                       "title": title[:100], "parent_node_token": parent_token})
                node = data["node"]
                listing[title] = node
                self.fresh.add(node["node_token"])
                log(f"   + 新建节点 {title}")
            return node

    # --- 文档内容 ---

    def convert(self, markdown):
        return self.call("POST", "/docx/v1/documents/blocks/convert",
                         json={"content_type": "markdown", "content": markdown})

    def block_children(self, doc_id, block_id):
        items, page = [], None
        while True:
            params = {"page_size": 500, "document_revision_id": -1}
            if page:
                params["page_token"] = page
            data = self.call("GET", f"/docx/v1/documents/{doc_id}/blocks/{block_id}/children",
                             params=params)
            items.extend(data.get("items", []))
            if not data.get("has_more"):
                return items
            page = data.get("page_token")

    def clear_doc(self, doc_id):
        ids = [b["block_id"] for b in self.block_children(doc_id, doc_id)]
        if ids:
            self.delete_children(doc_id, doc_id, 0, len(ids))

    def delete_children(self, doc_id, block_id, start, end):
        if end <= start:
            return
        self.call("DELETE", f"/docx/v1/documents/{doc_id}/blocks/{block_id}/children/batch_delete",
                  json={"start_index": start, "end_index": end})

    def insert_blocks(self, doc_id, parent_id, blocks, index=0):
        created = []
        for i in range(0, len(blocks), BLOCK_BATCH):
            batch = blocks[i:i + BLOCK_BATCH]
            data = self.call("POST", f"/docx/v1/documents/{doc_id}/blocks/{parent_id}/children",
                             params={"document_revision_id": -1},
                             json={"children": batch, "index": index + i})
            created.extend(data.get("children", []))
        return created

    def write_doc(self, doc_id, data, fresh=False):
        """两阶段写入：先插顶层块，再补容器块内容，最后给图片块上传素材。"""
        tree = split_tables(build_tree(data))
        img_urls = {i["block_id"]: i["image_url"]
                    for i in data.get("block_id_to_image_urls", []) if i.get("block_id")}
        if not fresh:
            self.clear_doc(doc_id)
        created = self.insert_blocks(doc_id, doc_id, [strip_children(b) for b in tree])
        for src, dst in zip(tree, created):
            self._after(doc_id, src, dst, img_urls)
        self._fix_failed_images(doc_id)

    def _after(self, doc_id, src, dst, img_urls):
        if src.get("block_type") == 27:
            url = img_urls.get(src.get("_src_id"), "")
            if dst.get("block_id"):
                if not url or not self.upload_image(doc_id, dst["block_id"], url):
                    self._img_failed[dst["block_id"]] = url
            return
        self._fill(doc_id, src, dst, img_urls)

    def _fix_failed_images(self, doc_id):
        """上传失败的图片块不留空白，换成一行文字链接。"""
        for block_id, url in list(self._img_failed.items()):
            for attempt in range(2):  # 偶发超时重试一次
                try:
                    block = self.call("GET", f"/docx/v1/documents/{doc_id}/blocks/{block_id}").get("block", {})
                    parent = block.get("parent_id") or doc_id
                    kids = self.block_children(doc_id, parent)
                    idx = next((i for i, k in enumerate(kids) if k["block_id"] == block_id), None)
                    if idx is None:
                        break
                    self.delete_children(doc_id, parent, idx, idx + 1)
                    elements = [{"text_run": {"content": "图片未同步：", "text_element_style": {}}}]
                    if url:
                        elements.append({"text_run": {"content": url,
                                                      "text_element_style": {"link": {"url": url}}}})
                    else:
                        elements.append({"text_run": {"content": "（源文件里没有这张图）",
                                                      "text_element_style": {}}})
                    self.insert_blocks(doc_id, parent, [{
                        "block_type": 2, "text": {"elements": elements},
                    }], index=idx)
                    break
                except Exception as exc:
                    log(f"   ! 替换失败图片块出错（第 {attempt + 1} 次）: {exc}")
                    time.sleep(2)
        self._img_failed.clear()

    def _fill(self, doc_id, src, dst, img_urls):
        src_kids = src.get("children") or []
        if not src_kids or not dst.get("block_id"):
            return
        dst_kids = self.block_children(doc_id, dst["block_id"])
        if not dst_kids:
            # 服务端没预生成子块（嵌套列表等），直接插到父块下
            created = self.insert_blocks(doc_id, dst["block_id"],
                                         [strip_children(b) for b in src_kids], index=0)
            for s, d in zip(src_kids, created):
                self._after(doc_id, s, d, img_urls)
            return
        # 表格这类容器：服务端已生成单元格，逐个填内容并清掉占位空块
        for src_child, dst_child in zip(src_kids, dst_kids):
            grand = src_child.get("children") or []
            placeholder_ids = dst_child.get("children") or []
            if len(grand) == 1 and placeholder_ids and grand[0].get("block_type") == 2:
                # 单元格只有一段文本：直接改写占位块，省掉一次插入 + 一次删除
                self.patch_text(doc_id, placeholder_ids[0], grand[0]["text"]["elements"])
                if len(placeholder_ids) > 1:
                    self.delete_children(doc_id, dst_child["block_id"], 1, len(placeholder_ids))
                continue
            placeholders = len(placeholder_ids)
            created = []
            if grand:
                created = self.insert_blocks(doc_id, dst_child["block_id"],
                                             [strip_children(b) for b in grand], index=0)
            if placeholders:
                self.delete_children(doc_id, dst_child["block_id"],
                                     len(grand), len(grand) + placeholders)
            for g_src, g_dst in zip(grand, created):
                self._after(doc_id, g_src, g_dst, img_urls)

    def patch_text(self, doc_id, block_id, elements):
        self.call("PATCH", f"/docx/v1/documents/{doc_id}/blocks/{block_id}",
                  params={"document_revision_id": -1},
                  json={"update_text_elements": {"elements": elements}})

    def upload_image(self, doc_id, block_id, url):
        """下载图片 → 以图片块为 parent 上传素材 → replace_image 填回。"""
        try:
            r = requests.get(url, timeout=180)
            if r.status_code != 200:
                log(f"   ! 图片下载失败 {url[-60:]} ({r.status_code})")
                return False
            content = r.content
            name = requests.utils.unquote(url.rsplit("/", 1)[-1].split("?")[0]) or "image.png"
            if not self.token or time.time() > self.token_exp:
                self._refresh()
            self._throttle()
            resp = self.session.post(
                f"{API}/drive/v1/medias/upload_all",
                headers={"Authorization": "Bearer " + self.token},
                files={"file": (name, content)},
                data={"file_name": name, "parent_type": "docx_image",
                      "parent_node": block_id, "size": str(len(content))},
                timeout=180)
            body = resp.json()
            if body.get("code") != 0:
                log(f"   ! 图片上传失败 {name}: {body.get('code')} {body.get('msg')}")
                return False
            self.call("PATCH", f"/docx/v1/documents/{doc_id}/blocks/{block_id}",
                      params={"document_revision_id": -1},
                      json={"replace_image": {"token": body["data"]["file_token"]}})
            return True
        except Exception as exc:
            log(f"   ! 图片异常 {url[-60:]}: {exc}")
            return False


def build_tree(data):
    """转换接口返回扁平块列表，children 里是块 id，需要重建成可插入的嵌套结构。

    插入前必须去掉 block_id / parent_id（临时值）和 table 的 merge_info（只读）。
    """
    by_id = {b["block_id"]: b for b in data.get("blocks", []) if b.get("block_id")}

    def build(bid):
        block = dict(by_id[bid])
        block["_src_id"] = block.pop("block_id", "")
        block.pop("parent_id", None)
        block.pop("parent_type", None)
        kids = block.get("children")
        if isinstance(kids, list) and kids and isinstance(kids[0], str):
            block["children"] = [build(k) for k in kids if k in by_id]
        return drop_merge_info(block)

    order = data.get("first_level_block_ids") or [b["block_id"] for b in data.get("blocks", [])]
    return [build(bid) for bid in order if bid in by_id]


MAX_TABLE_ROWS = 9  # 实测单表最多 9 行，超了报 invalid param


def split_tables(blocks):
    """超过 9 行的表格拆成多个表，后续分块重复表头行。"""
    out = []
    for block in blocks:
        if block.get("block_type") == 31:
            prop = block.get("table", {}).get("property", {})
            rows, cols = prop.get("row_size", 0), prop.get("column_size", 0)
            cells = block.get("children") or []
            if rows > MAX_TABLE_ROWS and cols and len(cells) == rows * cols:
                header, body = cells[:cols], cells[cols:]
                step = MAX_TABLE_ROWS - 1
                for i in range(0, len(body), step):
                    chunk = header + body[i:i + step]
                    piece = dict(block)
                    piece["table"] = {"property": dict(prop, row_size=len(chunk) // cols)}
                    piece["children"] = chunk
                    out.append(piece)
                continue
        if block.get("children"):
            block = dict(block)
            block["children"] = split_tables(block["children"])
        out.append(block)
    return out


def strip_children(block):
    """插入时不能带 children（表格单元格要由服务端生成），表格只保留 property。"""
    b = dict(block)
    b.pop("children", None)
    b.pop("_src_id", None)
    if b.get("block_type") == 31:
        b["table"] = {"property": b.get("table", {}).get("property", {})}
    return b


def drop_merge_info(node):
    """merge_info 是只读字段，带着插入会报 invalid param。"""
    if isinstance(node, dict):
        return {k: drop_merge_info(v) for k, v in node.items() if k != "merge_info"}
    if isinstance(node, list):
        return [drop_merge_info(v) for v in node]
    return node


# ---------- 主流程 ----------

def node_title(path):
    return posixpath.basename(path)[:-3]


def main():
    app_id = os.environ.get("FEISHU_APP_ID")
    app_secret = os.environ.get("FEISHU_APP_SECRET")
    if not app_id or not app_secret:
        sys.exit("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET")

    state = json.load(open(STATE_PATH, encoding="utf-8")) if os.path.exists(STATE_PATH) else {}
    files_state = state.setdefault("files", {})
    space_id = MANIFEST["space_id"]
    fs = Feishu(app_id, app_secret)

    root = fs.ensure_node(space_id, "", MANIFEST["root_title"])
    log(f"根节点: {root['title']} ({root['node_token']})")

    tree = upstream_tree()
    files = select_files(tree)
    blob_sha = {i["path"]: i.get("sha") for i in tree if i.get("type") == "blob"}

    def needs_update(f):
        rec = files_state.get(f["path"])
        if not rec or rec.get("sha") != f["sha"]:
            return True
        if "imgs" not in rec:  # 旧状态没有图片记录，补跑一次
            return True
        # md 没变，但引用的图片变了（改了图、删了图）也要重写
        for img_path, sha in (rec.get("imgs") or {}).items():
            if blob_sha.get(img_path) != sha:
                return True
        return False

    todo = [f for f in files if needs_update(f)]
    log(f"上游命中 {len(files)} 个 md，待处理 {len(todo)} 个")

    # 上游内容暴增时不要硬跑：单次超过上限直接失败退出，避免烧光 Actions 配额
    max_files = MANIFEST.get("max_files_per_run", 300)
    if len(todo) > max_files:
        log(f"!! 待处理 {len(todo)} 篇，超过单次上限 {max_files}，"
            f"疑似上游目录结构变化或内容暴增，本次不处理。"
            f"请检查 manifest.json 的 dirs / exclude_globs。")
        sys.exit(1)

    workers = int(os.environ.get("SYNC_WORKERS", "4"))

    def process(f):
        path, sha = f["path"], f["sha"]
        try:
            parent = root["node_token"]
            for title in path.split("/")[:-1]:
                parent = fs.ensure_node(space_id, parent, title)["node_token"]
            node = fs.ensure_node(space_id, parent, node_title(path))
            doc_id = node["obj_token"]
            raw = fetch_raw(path)
            imgs = {p: blob_sha.get(p) for p in image_paths(raw, path)}
            data = fs.convert(transform(raw, path))
            total = len(data.get("blocks", []))
            if total > MANIFEST.get("max_blocks_per_doc", 8000):
                return (path, "skipped", {"sha": sha, "imgs": imgs, "skipped": "too_many_blocks"},
                        f"! 跳过 {path}：{total} 个块，超过上限")
            fs.write_doc(doc_id, data, fresh=node["node_token"] in fs.fresh)
            return (path, "ok",
                    {"sha": sha, "imgs": imgs,
                     "node_token": node["node_token"], "obj_token": doc_id},
                    f"✓ {path} ({total} 块)")
        except Exception as exc:  # 单篇失败不中断整体
            return path, "failed", None, f"✗ {path}: {exc}"

    ok = skipped = failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for path, status, record, msg in pool.map(process, todo):
            log("   " + msg)
            if record:
                files_state[path] = record
            ok += status == "ok"
            skipped += status == "skipped"
            failed += status == "failed"
            json.dump(state, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    if MANIFEST.get("delete_removed"):
        alive = {f["path"] for f in files}
        for path in list(files_state):
            if path not in alive:
                files_state.pop(path)

    json.dump(state, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    log(f"完成：更新 {ok}，跳过 {skipped}，失败 {failed}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
