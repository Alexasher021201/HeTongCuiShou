# -*- coding: utf-8 -*-
"""vector_kb.py —— 向量知识检索通道（本地 TF-IDF + ima 云端，双通道）。

「向量通道」总体设计（对应设计 v2 §4.4 knowledge_rag 角色）：

  ┌──────────────┐     查询词 q       ┌──────────────────┐
  │  用户查询 q  │ ─────────────────→ │ 通道1：本地向量   │  始终开启，零依赖
  │              │                    │ TF-IDF + 余弦    │  语料=模板/SOP/手册/规则
  └──────────────┘                    └──────────────────┘
       │                              ┌──────────────────┐
       └────────────────────────────→ │ 通道2：ima 云端   │  配置凭证后开启
                                      │ search_knowledge │  检索词按原文发送
                                      └──────────────────┘
                 两条通道的片段一律标记【待分析数据】，只允许注入上下文尾部，
                 不得直接采信其结论（设计 v2 §3.2 待分析数据纪律）。

说明（2026-10-16 用户口径）：
  · 用户自建云服务器运维，**脱敏 / 分级路由 / S3 拦截已整体删除** ——
    检索词不再经过 sanitize()，按用户输入原文发往所选通道（见 文档/系统现状与接续.md（10-16 口径））；
  · 本地通道不外发任何字节；台账数据本来就不在向量语料里（语料＝催收业务知识的白名单，
    见 CORPUS_DIRS / CORPUS_FILES）；
  · 索引文件 runtime/vector_index.json 只存词频向量，不含密钥。

仅依赖 Python 标准库。
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import ROOT          # noqa: E402  项目根目录

# ---------------------------------------------------------------- 常量
RUNTIME = ROOT / "runtime"              # 索引/缓存目录（与 server.py 共用）
INDEX_FILE = RUNTIME / "vector_index.json"   # 本地向量索引落盘位置
IMA_BASE = "https://ima.qq.com"              # ima 开放接口基址
IMA_SEARCH = "openapi/wiki/v1/search_knowledge"   # 知识内容检索路径（向量检索）

# 本地语料目录（台账数据不在语料里）
#
# 2026-11-23 用户口径「知识库输出数据异常」定案：语料是**白名单**，只收
# 「催收业务知识」，不收「这个系统怎么开发/怎么运维」。此前整目录收 `文档/`，
# 结果 140 块里 95 块是工程文档（待办与沿革 59 / 系统现状 16 / 开发约定 13 /
# 运维与测试 7），问「催款函怎么写」首条命中《运维与测试》。
# 所以这里按**目录逐个列**，不写 `文档` 根；新增说明文档也不会再被吸进来。
CORPUS_DIRS = [
    ("templates", ROOT / "templates"),        # 文书模板 A-E + 骨架 + 质检表
    ("文档/SOP", ROOT / "文档" / "SOP"),       # 催收作业技能（四层 SOP 精编）
]
# 单文件语料（doc_id 取「tag/文件名」）
CORPUS_FILES = [
    ("root", ROOT / "config.yaml"),                              # 催收策略规则外置（限期/时效/利息）
    ("文档", ROOT / "文档" / "催收具体操作手册(1).docx"),            # 第一层商务催收全套
]

# 语料文件扩展名：md/txt 直读，docx 走 zipfile 抽 word/document.xml
CORPUS_SUFFIXES = (".md", ".txt", ".docx")

# docx 正文没有 Markdown 标题，用序号行当标题（只对 docx 生效，不影响 md 切法）：
#   第一层：商务催收 / 附录A / 一、总则 / （一）正式催款函
_DOCX_HEADING_RE = re.compile(
    r"^(第[一二三四五六七八九十]+[层步]|[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）|"
    r"附[录件]\s*[A-Za-z一二三四五六七八九十])")

# 分块参数
CHUNK_SIZE = 400          # 每块目标字符数（按段落聚合，软上限）
TOP_K_DEFAULT = 4         # 默认返回片段数

# 索引结构版本（2026-11-23 起带企业归属，旧索引必须重建，否则企业隔离形同不存在）
# 3（2026-11-23）：语料改白名单 + 纳入 docx 操作手册。块数变了 → 必须重建，
# 否则磁盘上那份旧索引（140 块、含工程文档）会一直被复用。
# 4（2026-11-26）：分区模板作废，模板文件从 `templates/金泽数智/*.md` 提到
# `templates/*.md` → 所有模板块的 doc_id 变了（旧的指着已不存在的路径）。
# 指纹不一致本来也会触发重建，但 doc_id 是索引的对外标识，一律按「升版本」处理，
# 不让「指纹刚好没变」这种巧合留下旧 doc_id。
INDEX_SCHEMA = 4


# ---------------------------------------------------------------- 数据结构
@dataclass
class Chunk:
    """一个可检索的知识块（语料文件按标题/段落切分后的最小单元）。"""
    doc_id: str           # 语料标识，如 "文档/SOP/催收作业技能.md"
    title: str            # 块标题（就近的 # 标题，无则取首行截断）
    text: str             # 块正文
    vector: dict = field(default_factory=dict)   # 词项 -> 词频（TF 部分）
    company: str = ""     # 归属企业标签（"" = 公共语料，所有企业可见）

    def to_json(self) -> dict:
        return {"doc_id": self.doc_id, "title": self.title,
                "text": self.text, "vector": self.vector,
                "company": self.company}


# ---------------------------------------------------------------- 语料读取与分块
def _docx_text(path: Path) -> str:
    """从 .docx 抽纯文本（纯标准库：zip → word/document.xml → 去标签）。

    只做一件事：把 `<w:p>` 段落翻成换行、`<w:tab>` 翻成空格，其余标签全部剥掉。
    故意不处理表格/页眉/批注——`_split_chunks` 是按 Markdown 标题切的，
    表格结构喂进去反而变成一堆无标题碎片。抽不出来（老 .doc、加密、损坏）
    一律返回空串，由调用方跳过，不能因为一个文件读不了就让整个索引建不起来。
    """
    if path.suffix.lower() != ".docx":
        return ""
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
    except Exception:
        return ""
    xml = re.sub(r"<w:tab\b[^>]*/>", " ", xml)
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:br\b[^>]*/>", "\n", xml)
    text = re.sub(r"<[^>]+>", "", xml)
    text = (text.replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", '"').replace("&apos;", "'")
                .replace("&amp;", "&"))
    # 压缩连续空行，避免 <w:p/> 空段落撑出大片空白影响分块
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _heading_re(path: Path):
    """docx 才启用序号标题切分；md/txt 保持原样（它们的 # 标题已经够用）。"""
    return _DOCX_HEADING_RE if path.suffix.lower() == ".docx" else None


def _read_corpus(path: Path) -> str:
    """读语料正文：docx 走抽取，其余按 utf-8 直读。读不了返回空串。"""
    try:
        if path.suffix.lower() == ".docx":
            return _docx_text(path)
        return path.read_text(encoding="utf-8")
    except Exception:
        return ""


def _iter_md_files(base: Path, tag: str):
    """遍历语料目录下的 md/txt/docx 文件，产出 (doc_id, 路径)。

    doc_id 取「相对语料目录的路径」而非仅文件名：语料目录以后若再拆子目录，
    同名的 模板A_催款函.md 并存时只取文件名必然互相覆盖（doc_id 撞车）。
    2026-11-26 分区模板作废后 `templates/` 下已无子目录，这里照样按相对路径走 ——
    不为了「现在正好没有子目录」把这段退化成取文件名，退化了下次再拆就撞车。
    """
    if not base.exists():
        return
    for f in sorted(base.rglob("*")):
        if f.is_file() and f.suffix.lower() in CORPUS_SUFFIXES:
            rel = f.relative_to(base).as_posix()
            yield f"{tag}/{rel}", f


def _company_of(doc_id: str) -> str:
    """从 doc_id 反推企业归属标签（2026-11-23 知识库按企业隔离）。

    规则只有一条：`templates/<标签>/…` 里的文件属于 <标签> 这家企业，
    其余（`templates/` 根下的模板、`文档/` 下的系统说明与 SOP、根目录 config.yaml）
    都是公共语料，company=""，所有企业可见。

    为什么挂在目录上而不是写一张对照表：语料是磁盘上的文件，目录就是唯一事实；
    再造一张「文件→企业」的表就是第二份真相，迟早对不上。

    2026-11-26 分区模板作废后 `templates/` 下没有子目录了，这条规则当前对模板
    恒返回 ""（模板一律公共）。**规则保留不删** —— 它由路径推出来、零维护成本，
    而「以后要不要再按企业拆语料」是业务问题，不该顺手把能力焊掉。
    """
    parts = str(doc_id or "").split("/")
    if len(parts) >= 3 and parts[0] == "templates":
        return parts[1].strip()
    return ""


def _split_chunks(text: str, doc_id: str,
                  heading_re: re.Pattern | None = None) -> list[Chunk]:
    """按标题 + 段落把文档切成检索块。

    切分策略：一级/二级标题（# / ##）开新块；超过 CHUNK_SIZE 的长块
    再按空行硬切。保证每块语义相对完整，向量更纯。

    `heading_re`：额外标题形态（docx 用）。从 Word 抽出来的正文没有 Markdown
    标题，只有「第二层：行政监管施压」「（一）正式催款函」这类序号行；不给它
    一条规则，5600 字的手册只会按 800 字硬切，块标题全是半句话，检索命中后
    标题栏显示的前 40 字对用户没有任何定位价值。
    """
    chunks: list[Chunk] = []
    cur_title, cur_lines = "", []
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"^(#{1,3})\s+(.*)", s)
        title = m.group(2).strip() if m else ""
        if not m and heading_re is not None:
            if heading_re.match(s) and len(s) <= 40:   # 序号行 + 不长 → 当标题，不误伤正文
                m, title = True, s[:40]                # 标题就用整行（含「（一）」前缀）
        if m and len(cur_lines) >= 2:          # 标题出现且已有内容 → 开新块
            chunks.append(_mk_chunk(doc_id, cur_title, cur_lines))
            cur_title, cur_lines = title, [line]
        else:
            if m and not cur_title:
                cur_title = title
            cur_lines.append(line)
        if sum(len(x) for x in cur_lines) > CHUNK_SIZE * 2:
            chunks.append(_mk_chunk(doc_id, cur_title, cur_lines))
            cur_lines = []
    if cur_lines:
        chunks.append(_mk_chunk(doc_id, cur_title, cur_lines))
    return chunks


def _mk_chunk(doc_id: str, title: str, lines: list[str]) -> Chunk:
    body = "\n".join(lines).strip()
    if not title:
        title = (body.splitlines() or [""])[0][:30]
    return Chunk(doc_id=doc_id, title=title, text=body)


# ---------------------------------------------------------------- 向量化
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]|[A-Za-z0-9]+")


def tokenize(text: str) -> list[str]:
    """分词：中文按单字 + 相邻双字（bigram），英文/数字按词。

    中文没有天然空格分隔，单字召回率高、双字提高区分度——
    这是零依赖场景下最实用的稀疏向量方案（无需分词库）。
    """
    out: list[str] = []
    for m in _TOKEN_RE.finditer(text):
        out.append(m.group(0).lower())
    # 相邻双字组合（仅中文字符之间）
    bigrams = [out[i] + out[i + 1] for i in range(len(out) - 1)
               if len(out[i]) == 1 and len(out[i + 1]) == 1]
    return out + bigrams


def _tf(tokens: list[str]) -> dict:
    """词项频率（Term Frequency）→ 归一化字典。"""
    tf: dict[str, float] = {}
    for t in tokens:
        tf[t] = tf.get(t, 0.0) + 1.0
    return tf


def _idf(doc_freq: dict, n_docs: int) -> dict:
    """逆文档频率（IDF）：平滑公式 ln((1+N)/(1+df)) + 1，避免除零。"""
    return {t: math.log((1 + n_docs) / (1 + df)) + 1.0 for t, df in doc_freq.items()}


class VectorIndex:
    """本地向量索引：TF-IDF 加权的稀疏向量 + 余弦相似度检索。"""

    def __init__(self):
        self.chunks: list[Chunk] = []       # 全部知识块
        self.idf: dict = {}                 # 词项 → IDF 权重
        self.built_at: float = 0.0          # 索引构建时间戳

    # ---------------------------------------------------------- 构建
    def build(self) -> "VectorIndex":
        """扫描语料目录 → 分块 → 向量化 → 计算 IDF → 落盘。"""
        chunks: list[Chunk] = []
        for tag, base in CORPUS_DIRS:
            for doc_id, path in _iter_md_files(base, tag):
                text = _read_corpus(path)
                if text:
                    chunks.extend(_split_chunks(text, doc_id, _heading_re(path)))
        for tag, path in CORPUS_FILES:
            if path.exists():
                text = _read_corpus(path)
                if text:                       # docx 抽不出文本时整份跳过，不建空块
                    chunks.extend(_split_chunks(text, f"{tag}/{path.name}",
                                                _heading_re(path)))
        # 企业归属标签（按目录定，见 _company_of）；公共语料留空
        for c in chunks:
            c.company = _company_of(c.doc_id)
        # 文档频率统计（以“块”为文档单位）
        doc_freq: dict = {}
        for c in chunks:
            c.vector = _tf(tokenize(c.title + "\n" + c.text))
            for t in c.vector:
                doc_freq[t] = doc_freq.get(t, 0) + 1
        self.chunks = chunks
        self.idf = _idf(doc_freq, len(chunks))
        self.built_at = time.time()
        self.save()
        return self

    # ---------------------------------------------------------- 检索
    def search(self, query: str, top_k: int = TOP_K_DEFAULT,
               companies: object = None) -> list[dict]:
        """余弦相似度 Top-K 检索。返回 [{doc_id,title,snippet,score}]。

        `companies` ＝ 当前身份能看的**企业标签**集合（2026-11-23 知识库按企业隔离）：
          · None  → 不按企业过滤（超管 / 后台作业）；
          · 空集  → 只看公共语料（没有企业归属的账号）；
          · {...} → 公共语料 + 标签命中的企业语料。
        判定在**打分前**做：别人的企业语料连参与排序的资格都没有，
        不是「排完再删」，避免 Top-K 里被挤掉名额后结果莫名其妙变少。
        """
        if not self.chunks:
            self.load_or_build()
        allow = None if companies is None else {str(x).strip() for x in companies}
        q_tf = _tf(tokenize(query))
        q_vec = {t: f * self.idf.get(t, 1.0) for t, f in q_tf.items()}
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
        scored = []
        for c in self.chunks:
            if allow is not None and c.company and c.company not in allow:
                continue                       # 别的企业的语料：连打分都不打
            dot = sum(w * q_vec[t] for t, w in c.vector.items()
                      if t in q_vec)
            c_norm = math.sqrt(sum((w * self.idf.get(t, 1.0)) ** 2
                                   for t, w in c.vector.items())) or 1.0
            score = dot / (q_norm * c_norm)
            if score > 0.02:                       # 相似度过低的块直接丢弃
                scored.append({"doc_id": c.doc_id, "title": c.title,
                               "snippet": c.text[:500], "score": round(score, 4),
                               "full": c.text})
        scored.sort(key=lambda x: -x["score"])
        return scored[:top_k]

    # ---------------------------------------------------------- 持久化
    def save(self) -> None:
        """索引落盘（含 mtime 指纹，供增量重建判断）。原子写：不留半截索引给别的进程读。"""
        RUNTIME.mkdir(exist_ok=True)
        payload = {"schema": INDEX_SCHEMA,
                   "built_at": self.built_at,
                   "fingerprints": corpus_fingerprints(),
                   "chunks": [c.to_json() for c in self.chunks],
                   "idf": self.idf}
        text = json.dumps(payload, ensure_ascii=False)
        try:
            from ledger import write_text_atomic
            write_text_atomic(INDEX_FILE, text)
        except Exception:                              # ledger 不可用（单文件场景）→ 退回普通写
            INDEX_FILE.write_text(text, encoding="utf-8")

    def load(self) -> bool:
        """尝试从磁盘加载索引；文件不存在、损坏、**结构版本不符**返回 False。

        2026-11-23：加结构版本。旧索引里的块没有 `company` 字段，加载后全部算
        「公共语料」——企业隔离会静默失效（不报错、不提示，最坏的那种）。
        版本不符一律当没有索引 → 触发重建，宁可多花一次构建时间。
        """
        if not INDEX_FILE.exists():
            return False
        try:
            data = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
            if int(data.get("schema") or 0) != INDEX_SCHEMA:
                return False
            self.chunks = [Chunk(**c) for c in data.get("chunks", [])]
            self.idf = data.get("idf", {})
            self.built_at = data.get("built_at", 0.0)
            return bool(self.chunks)
        except Exception:
            return False

    def load_or_build(self) -> "VectorIndex":
        """语料有变化（指纹不一致）时自动重建，否则复用磁盘索引。

        ⚠️ 2026-10-15 全量自检修复：本方法会被 **GET 接口**调用（/api/kb_status、
        /api/kb_search、/api/chat），而「指纹不一致」时它要**写盘** —— 索引文件一旦不可写
        （只读盘、权限被拒、被占用），这些接口就整体 500，连「拿旧索引先顶上」都做不到
        （实测：改动被索引的语料文件触发指纹变化后，/api/kb_status 稳定 500 PermissionError）。
        现在：重建后的落盘失败**只记一笔警告**，本次照样返回内存里已经建好的索引。"""
        need = True
        try:
            need = (not self.load()) or corpus_fingerprints() != _saved_fingerprints()
        except Exception:                              # 指纹读取失败（目录被删等）→ 直接重建
            need = True
        if need:
            self.build()
            try:
                self.save()
            except Exception as e:                     # 写不进去不影响本次检索/状态查询
                self.save_error = f"{type(e).__name__}: {e}"
        return self

    def stats(self) -> dict:
        """通道状态：块数 / 词汇量 / 构建时间（+ 落盘失败时的警告，便于前端提示）。

        2026-11-28 补 `chars` / `avg_chars`：只有块数看不出切得碎不碎 ——
        同样 76 块，平均 200 字和平均 800 字是完全不同的检索效果。
        """
        _chars = sum(len(c.text or "") for c in self.chunks)
        out = {"chunks": len(self.chunks), "vocab": len(self.idf),
               "chars": _chars,
               "avg_chars": int(round(_chars / len(self.chunks))) if self.chunks else 0,
               "built_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(self.built_at)),
               "schema": INDEX_SCHEMA,
               "companies": sorted({c.company for c in self.chunks if c.company}),
               "shared_chunks": sum(1 for c in self.chunks if not c.company)}
        if getattr(self, "save_error", ""):
            out["save_error"] = self.save_error
        return out


def corpus_fingerprints() -> dict:
    """语料指纹：文件名 + mtime → 用于判断索引是否需要重建。"""
    fp: dict = {}
    for tag, base in CORPUS_DIRS:
        for doc_id, path in _iter_md_files(base, tag):
            fp[doc_id] = path.stat().st_mtime
    for tag, path in CORPUS_FILES:
        if path.exists():
            fp[f"{tag}/{path.name}"] = path.stat().st_mtime
    return fp


def _saved_fingerprints() -> dict:
    """读取落盘索引里保存的指纹（文件损坏时视为不一致 → 触发重建）。"""
    try:
        return json.loads(INDEX_FILE.read_text(encoding="utf-8")).get("fingerprints", {})
    except Exception:
        return {}


# ---------------------------------------------------------------- ima 云端通道
def _ima_credentials() -> tuple[str, str]:
    """ima 凭证：优先 runtime/config.json（server 侧配置），环境变量兜底。

    与 HR 系统一致：环境变量 IMA_OPENAPI_CLIENTID / IMA_OPENAPI_APIKEY。
    """
    client_id = api_key = ""
    cfg_file = RUNTIME / "config.json"
    try:
        if cfg_file.exists():
            ima = json.loads(cfg_file.read_text(encoding="utf-8")).get("ima", {})
            client_id = (ima.get("client_id") or "").strip()
            api_key = (ima.get("api_key") or "").strip()
    except Exception:
        pass
    client_id = client_id or os.environ.get("IMA_OPENAPI_CLIENTID", "")
    api_key = api_key or os.environ.get("IMA_OPENAPI_APIKEY", "")
    return client_id, api_key


def ima_vector_search(query: str, limit: int = 5) -> dict:
    """ima 云端向量检索通道。

    返回 {ok, results:[{source,snippet}], error}；任何失败都降级（ok=False），
    由调用方回退本地通道，绝不中断业务。
    """
    client_id, api_key = _ima_credentials()
    if not client_id or not api_key:
        return {"ok": False, "error": "ima 凭证未配置（设置页或环境变量）",
                "results": []}
    # 检索词按原文发送（2026-10-16 用户口径：脱敏闸门已删除 —— 见 文档/系统现状与接续.md（10-16 口径））
    body = json.dumps({"query": query, "limit": limit},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{IMA_BASE}/{IMA_SEARCH}", data=body, method="POST",
        headers={"ima-openapi-clientid": client_id,
                 "ima-openapi-apikey": api_key,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "results": []}
    # 响应字段做宽容解析（info_list / results / data 三种形态都认）
    raw = (data.get("info_list") or data.get("results")
           or data.get("data") or [])
    results = [{"source": r.get("source") or r.get("name") or r.get("title") or "",
                "snippet": "【待分析数据】" + str(r.get("snippet") or
                                                r.get("content") or "")[:500]}
               for r in raw if isinstance(r, dict)][:limit]
    return {"ok": True, "results": results, "error": ""}


def corpus_sources() -> list[str]:
    """语料来源清单（目录标签 + 单文件 doc_id），给状态接口/界面显示用。

    2026-11-23：原来接口里只列 `CORPUS_DIRS`，改成白名单后 `config.yaml` 和
    操作手册 docx 都不在目录里 → 状态页显示"语料只有 templates 和 文档/SOP"，
    与索引实际内容对不上。清单只在这里算一次，别在 server 里再拼一份。
    """
    out = [tag for tag, _ in CORPUS_DIRS]
    out += [f"{tag}/{p.name}" for tag, p in CORPUS_FILES if p.exists()]
    return out


def companies_in_corpus() -> list[str]:
    """语料里出现过的企业标签（磁盘事实，不查库）。

    给「设置页/状态接口」用来对照：语料目录叫 晨越/ 、企业表里叫 晨越建管 ——
    名字对不上时这块语料谁都搜不到（fail closed），必须能在这里看见，不能靠猜。
    """
    tags: set[str] = set()
    for tag, base in CORPUS_DIRS:
        for doc_id, _p in _iter_md_files(base, tag):
            c = _company_of(doc_id)
            if c:
                tags.add(c)
    return sorted(tags)


# ---------------------------------------------------------------- 统一入口
def search(query: str, top_k: int = TOP_K_DEFAULT,
           use_ima: bool = True, companies: object = None) -> dict:
    """向量通道统一入口：本地通道（必有）+ ima 云端通道（可选）。

    `companies`：当前身份能看的企业标签集合（None ＝ 不按企业过滤，超管/后台）。
    见 `VectorIndex.search`。

    返回结构：
      { query, local: [...], ima: {ok, results, error}, snippets_for_prompt, scope }
    snippets_for_prompt 是拼接好的【待分析数据】文本块，供对话注入上下文尾部。
    """
    idx = VectorIndex().load_or_build()
    local = idx.search(query, top_k, companies)
    # ima 是**一个外部知识库**，里面没有企业维度，没法按企业裁 ——
    # 所以非超管身份默认不查它（漏一条比漏一片好）；管理员确认「ima 里只有公共资料」
    # 后可置 HTCS_KB_IMA_SHARED=1 对所有企业开放。
    _scope_ok = companies is None or \
        os.environ.get("HTCS_KB_IMA_SHARED", "").strip() in ("1", "true", "yes")
    if use_ima and not _scope_ok:
        ima = {"ok": False, "results": [],
               "error": "ima 通道无企业维度，已按企业隔离关闭（HTCS_KB_IMA_SHARED=1 可开放）"}
    else:
        ima = ima_vector_search(query) if use_ima else \
            {"ok": False, "results": [], "error": "未启用"}
    # 组装提示词片段：本地片段 + ima 片段，统一打【待分析数据】标记
    parts = [f"[{i+1}] {h['doc_id']} · {h['title']}\n{h['snippet']}"
             for i, h in enumerate(local)]
    if ima.get("ok"):
        parts += [f"[ima] {r['source']}\n{r['snippet']}" for r in ima["results"]]
    return {"query": query, "local": local, "ima": ima,
            "snippets_for_prompt": "\n\n".join(parts),
            "scope": "all" if companies is None else sorted(companies)}


# ---------------------------------------------------------------- 命令行
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="向量知识检索通道（本地 TF-IDF + ima 云端）")
    ap.add_argument("query", nargs="?", default="", help="检索词")
    ap.add_argument("--top", type=int, default=TOP_K_DEFAULT, help="返回条数")
    ap.add_argument("--rebuild", action="store_true", help="强制重建本地索引")
    ap.add_argument("--no-ima", action="store_true", help="只用本地通道")
    args = ap.parse_args()
    if args.rebuild:
        VectorIndex().build()
        print("索引已重建")
    idx = VectorIndex().load_or_build()
    print("通道状态:", idx.stats())
    if args.query:
        res = search(args.query, args.top, use_ima=not args.no_ima)
        for h in res["local"]:
            print(f"  {h['score']:.3f}  {h['doc_id']} · {h['title']}")
        print("ima 通道:", "OK" if res["ima"]["ok"] else res["ima"]["error"])
