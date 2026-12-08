"""结构化术语表与联网译名校准引擎。

功能：
1. 向下兼容旧纯文本术语表，同时支持结构化 JSON 存储（存在现有 `manga.glossary` 列中，不改库结构）；
2. 三级来源优先级：`manual`（用户手改/锁定）> `web`（联网精确校验）> `auto`（每话真实 OCR 静默追加）；
3. 联网查译名：优先 Bangumi API（精确日文原名匹配 + 角色日文/中文/别名/性别），
   必要时辅以中文维基百科角色段 + 基于联网资料的 LLM 对齐（绝不无锚点瞎编）；
4. 每话翻完静默增量提取：仅基于本话真实 (OCR原文, 译文)，不走网络搜索，只追加新词，永不覆盖已有条目；
5. 统一渲染为翻译 Prompt：硬锁「日文→中文 + 性别/称呼」，软参考极简口吻，不限制模型正常翻译发挥。
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger("SaberGlossary")

BGM_API_BASE = "https://api.bgm.tv/v0"
BGM_LEGACY_SEARCH = "https://api.bgm.tv/search/subject"
BGM_HEADERS = {
    "User-Agent": "RawMangaManager/1.0 (glossary-lookup)",
    "Accept": "application/json",
}
WIKI_API_URL = "https://zh.wikipedia.org/w/api.php"


def _make_http_session() -> requests.Session:
    """带自动重试的会话，避免代理偶发 SSL EOF / 10053 断连导致静默搜不到。"""
    session = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=2,
        backoff_factor=0.4,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(BGM_HEADERS)
    return session


_HTTP = _make_http_session()

# 静默增量提取黑名单：常见泛称/普通日常词/非专名后缀，防止术语表无限膨胀
_GENERIC_STOPWORDS = frozenset({
    "出界", "先生", "先輩", "後輩", "会長", "副会長", "社長", "部長", "委員長", "理事長",
    "校長", "監督", "担任", "友達", "親友", "彼氏", "彼女", "家族", "学校", "学園",
    "教室", "部活", "クラス", "クラスメイト", "みんな", "みんなさん", "皆さん",
    "お母さん", "お父さん", "お姉ちゃん", "お兄ちゃん", "お姉さん", "お兄さん",
    "ママ", "パパ", "兄貴", "姉貴", "自分", "相手", "人間", "世界", "日本", "東京",
})
_NON_PROPER_SUFFIXES = ("担当", "状態", "モード", "レベル", "タイム", "チャンス", "ルール", "ポイント")


def normalize_proxy_url(raw: str) -> str:
    """规范化代理地址：例如 '127.0.0.1:7890' -> 'http://127.0.0.1:7890'，空串返回 ''。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    return text


def detect_system_proxy() -> str:
    """读取当前操作系统或环境变量配置的代理地址（用于设置页一键填充）。"""
    import urllib.request

    proxies = urllib.request.getproxies() or {}
    for key in ("https", "http", "all"):
        val = str(proxies.get(key) or "").strip()
        if val:
            return normalize_proxy_url(val)
    return ""


def _resolve_proxies(proxy: Optional[str] = None) -> Optional[Dict[str, str]]:
    if proxy is None:
        try:
            from .config import config as saber_config
            proxy = saber_config.glossary_proxy
        except Exception:      # noqa: BLE001
            proxy = ""
    norm = normalize_proxy_url(proxy or "")
    if not norm:
        return None
    return {"http": norm, "https": norm}

SOURCE_LABELS = {
    "manual": "手动",
    "web": "联网",
    "auto": "自动",
}

_PAIR_SPLIT_RE = re.compile(r"\s*(?:=>|->|→|=|:|：)\s*")
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_WS_RE = re.compile(r"[\s\u3000]+")
_PUNCT_RE = re.compile(r"[^\w\u3040-\u30ff\u3400-\u9fff]+")


@dataclass
class GlossaryEntry:
    src: str
    dst: str
    note: str = ""
    source: str = "manual"      # manual | web | auto
    aliases: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "src": self.src.strip(),
            "dst": self.dst.strip(),
            "note": self.note.strip(),
            "source": self.source if self.source in SOURCE_LABELS else "manual",
        }
        clean_aliases = [a.strip() for a in (self.aliases or []) if a and a.strip() and a.strip() != data["dst"]]
        if clean_aliases:
            data["aliases"] = list(dict.fromkeys(clean_aliases))
        return data

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> Optional["GlossaryEntry"]:
        if not isinstance(raw, dict):
            return None
        src = str(raw.get("src") or "").strip()
        dst = str(raw.get("dst") or "").strip()
        if not src and not dst:
            return None
        note = str(raw.get("note") or "").strip()
        source = str(raw.get("source") or "manual").strip().lower()
        if source not in SOURCE_LABELS:
            source = "manual"
        raw_aliases = raw.get("aliases") or []
        aliases = [str(a).strip() for a in raw_aliases if str(a).strip()] if isinstance(raw_aliases, list) else []
        return cls(src=src, dst=dst, note=note, source=source, aliases=aliases)


@dataclass
class GlossaryStore:
    entries: List[GlossaryEntry] = field(default_factory=list)
    web_subject: Optional[Dict[str, Any]] = None


def _norm_key(text: str) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).strip().lower()
    return _WS_RE.sub("", s)


def _norm_title(text: str) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).strip().lower()
    return _PUNCT_RE.sub("", s)


def parse_glossary(raw: Any) -> GlossaryStore:
    """解析术语表：支持结构化 JSON，也完全兼容历史纯文本格式。"""
    if isinstance(raw, GlossaryStore):
        return GlossaryStore(
            entries=[GlossaryEntry(e.src, e.dst, e.note, e.source, list(e.aliases)) for e in raw.entries],
            web_subject=dict(raw.web_subject) if isinstance(raw.web_subject, dict) else None,
        )
    text = str(raw or "").strip()
    if not text:
        return GlossaryStore()

    if text.startswith("{"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict) and isinstance(payload.get("entries"), list):
                entries: List[GlossaryEntry] = []
                for item in payload["entries"]:
                    entry = GlossaryEntry.from_dict(item)
                    if entry is not None:
                        entries.append(entry)
                subject = payload.get("web_subject")
                return GlossaryStore(
                    entries=entries,
                    web_subject=subject if isinstance(subject, dict) else None,
                )
        except (ValueError, TypeError):
            pass

    # 兼容历史纯文本：每行一条，支持 "原文=译文" / "原文→译文" / 纯中文词
    entries = []
    seen = set()
    for line in text.splitlines():
        line = line.strip().lstrip("-•*").strip()
        if not line or line.startswith("#"):
            continue
        note = ""
        # 可选提取行尾括号备注
        note_m = re.search(r"[（(]([^（）()]{1,40})[）)]\s*$", line)
        if note_m:
            note = note_m.group(1).strip()
            line = line[:note_m.start()].strip()
        parts = _PAIR_SPLIT_RE.split(line, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            src, dst = parts[0].strip(), parts[1].strip()
        else:
            src, dst = "", line
        key = (_norm_key(src), _norm_key(dst))
        if key in seen:
            continue
        seen.add(key)
        entries.append(GlossaryEntry(src=src, dst=dst, note=note, source="manual"))
    return GlossaryStore(entries=entries)


def serialize_glossary(store: GlossaryStore) -> str:
    """序列化为紧凑 JSON；无条目且无关联作品时返回空串。"""
    clean_entries = []
    for entry in store.entries:
        d = entry.to_dict()
        if d["src"] or d["dst"]:
            clean_entries.append(d)
    if not clean_entries and not store.web_subject:
        return ""
    payload: Dict[str, Any] = {"version": 1, "entries": clean_entries}
    if store.web_subject:
        payload["web_subject"] = store.web_subject
    return json.dumps(payload, ensure_ascii=False)


def format_glossary_for_prompt(raw_or_store: Any, max_entries: int = 80) -> str:
    """将术语表渲染为高命中率、不限制发挥的 Prompt 块。"""
    store = parse_glossary(raw_or_store)
    if not store.entries:
        return ""

    # 手动 > 联网 > 自动 排序展示，避免超长
    rank = {"manual": 0, "web": 1, "auto": 2}
    ordered = sorted(store.entries, key=lambda e: rank.get(e.source, 3))[:max_entries]

    lines = []
    has_notes = False
    for entry in ordered:
        note = entry.note.strip()
        if note:
            has_notes = True
        suffix = f"（{note}）" if note else ""
        if entry.src and entry.dst:
            lines.append(f"- {entry.src} → {entry.dst}{suffix}")
        elif entry.dst:
            lines.append(f"- {entry.dst}{suffix}")

    if not lines:
        return ""

    header = "以下是本漫画的专有名词与角色术语表（涉及以下人名或专有名词时，请严格采用指定中文译名）："
    body = "\n".join(lines)
    if has_notes:
        footer = (
            "\n注意：括号内的性别、称呼与简短口吻备忘仅用于在日文语境模糊时避免错译性别或称呼漂移；"
            "实际翻译仍须忠于当前气泡的日文原语气，切勿生硬套用口癖或强行夸张情绪。"
        )
    else:
        footer = "\n请确保同一人物与专有名词在全篇译名保持一致。"
    return f"{header}\n{body}{footer}"


def _entry_key(entry: GlossaryEntry) -> str:
    return _norm_key(entry.src) or f"dst:{_norm_key(entry.dst)}"


def _split_jp_name_tokens(name: str) -> List[str]:
    """拆分日文姓名（如 '黒戸 桃香' -> ['黒戸', '桃香']），用于校准单话只出现姓或名的 auto 条目。"""
    parts = [p.strip() for p in re.split(r"[\s\u3000・･/／]+", name or "") if len(p.strip()) >= 2]
    return parts if len(parts) >= 2 else []


def _match_auto_entry_to_web(auto_entry: GlossaryEntry, web_entries: Sequence[GlossaryEntry]) -> Optional[GlossaryEntry]:
    """尝试把一条 auto 新增术语与联网角色表匹配（精确 src 匹配优先，其次姓名片段唯一匹配）。"""
    auto_src = _norm_key(auto_entry.src)
    if not auto_src:
        return None
    for w in web_entries:
        if _norm_key(w.src) == auto_src:
            return w

    # 若 auto 条目只有姓或名（>=2 字），检查是否唯一命中某个联网全名的姓/名分段
    if len(auto_src) >= 2:
        token_hits = []
        for w in web_entries:
            tokens = [_norm_key(t) for t in _split_jp_name_tokens(w.src)]
            if auto_src in tokens:
                token_hits.append((w, tokens.index(auto_src)))
        if len(token_hits) == 1:
            w, tok_idx = token_hits[0]
            dst_parts = [p.strip() for p in re.split(r"[\s\u3000・･]+", w.dst or "") if p.strip()]
            # 若中文译名也有对应分段（如 "黑户 桃香"），取对应分段；否则仅保留原译名但补全备注
            if len(dst_parts) >= 2 and tok_idx < len(dst_parts):
                return GlossaryEntry(
                    src=auto_entry.src,
                    dst=dst_parts[tok_idx],
                    note=w.note or auto_entry.note,
                    source="web",
                    aliases=list(w.aliases),
                )
    return None


def merge_glossary_entries(
    existing: GlossaryStore,
    incoming: Sequence[GlossaryEntry],
    *,
    mode: str = "auto_append",
    skip_updated: bool = True,
) -> Tuple[GlossaryStore, Dict[str, List[str]]]:
    """按优先级合并术语表。

    mode:
      - "auto_append": 每话翻完静默增量追加，只加不存在的新词，永不改已有词条；
      - "web_sync":    详情页联网更新：
          * `manual` 永远保护不被覆盖；
          * `skip_updated=True`（默认）：跳过已有 `web`（之前更新过的）和 `manual`，
            仅校准未联网的 `auto` 新增条目 + 追加联网新发现条目；
          * `skip_updated=False`：允许刷新旧 `web` 与 `auto` 条目（`manual` 仍保护）。
    """
    merged = parse_glossary(existing)
    by_key: Dict[str, int] = {}
    for idx, entry in enumerate(merged.entries):
        by_key[_entry_key(entry)] = idx

    stats: Dict[str, List[str]] = {"added": [], "calibrated": [], "skipped": []}

    if mode == "auto_append":
        for item in incoming:
            src = item.src.strip()
            dst = item.dst.strip()
            if not src or not dst:
                continue
            key = _norm_key(src)
            if key in by_key:
                stats["skipped"].append(src)
                continue
            new_entry = GlossaryEntry(src=src, dst=dst, note=item.note.strip(), source="auto")
            by_key[key] = len(merged.entries)
            merged.entries.append(new_entry)
            stats["added"].append(f"{src} → {dst}")
        return merged, stats

    # mode == "web_sync"
    # 1. 先处理已有 auto 条目的姓名分段/精确校准
    handled_incoming_keys = set()
    for idx, cur in enumerate(merged.entries):
        if cur.source == "manual":
            continue
        if cur.source == "web" and skip_updated:
            continue
        matched = _match_auto_entry_to_web(cur, incoming)
        if matched is None:
            continue
        handled_incoming_keys.add(_entry_key(matched))
        new_dst = matched.dst.strip() or cur.dst
        new_note = matched.note.strip() or cur.note
        new_aliases = list(dict.fromkeys([*matched.aliases, *cur.aliases]))
        changed = (new_dst != cur.dst) or (new_note != cur.note) or (cur.source != "web")
        merged.entries[idx] = GlossaryEntry(
            src=cur.src,
            dst=new_dst,
            note=new_note,
            source="web",
            aliases=new_aliases,
        )
        if changed:
            stats["calibrated"].append(f"{cur.src}: {cur.dst} → {new_dst}")
        else:
            stats["skipped"].append(cur.src)

    # 2. 追加尚未存在的联网新条目（或非 skip_updated 时的刷新）
    for item in incoming:
        src = item.src.strip()
        dst = item.dst.strip()
        if not src or not dst:
            continue
        key = _entry_key(item)
        if key in handled_incoming_keys:
            continue
        if key in by_key:
            cur = merged.entries[by_key[key]]
            if cur.source == "manual" or (cur.source == "web" and skip_updated):
                stats["skipped"].append(src)
                continue
            # cur.source == "auto" 或 skip_updated=False
            merged.entries[by_key[key]] = GlossaryEntry(
                src=cur.src or src,
                dst=dst,
                note=item.note.strip() or cur.note,
                source="web",
                aliases=list(dict.fromkeys([*item.aliases, *cur.aliases])),
            )
            stats["calibrated"].append(f"{src}: {cur.dst} → {dst}")
        else:
            by_key[key] = len(merged.entries)
            merged.entries.append(
                GlossaryEntry(src=src, dst=dst, note=item.note.strip(), source="web", aliases=list(item.aliases))
            )
            stats["added"].append(f"{src} → {dst}")

    return merged, stats


# ---------------------------------------------------------------------------
# 联网查译名：Bangumi API + 中文维基百科辅助（仅详情页主动触发）
# ---------------------------------------------------------------------------

def _title_match_score(queries: Sequence[str], subject: Dict[str, Any]) -> float:
    norm_queries = [_norm_title(q) for q in queries if _norm_title(q)]
    if not norm_queries:
        return 0.0

    cand_titles = [subject.get("name") or "", subject.get("name_cn") or ""]
    for info in subject.get("infobox") or []:
        if info.get("key") in ("中文名", "别名"):
            val = info.get("value")
            if isinstance(val, str):
                cand_titles.append(val)
            elif isinstance(val, list):
                for sub in val:
                    if isinstance(sub, dict) and sub.get("v"):
                        cand_titles.append(str(sub["v"]))

    norm_cands = [_norm_title(t) for t in cand_titles if _norm_title(t)]
    best = 0.0
    for q in norm_queries:
        for c in norm_cands:
            if q == c:
                return 1.0
            if q in c or c in q:
                ratio = min(len(q), len(c)) / max(1, max(len(q), len(c)))
                best = max(best, 0.55 + 0.4 * ratio)
    return best


def _extract_bgm_infobox_fields(infobox: Sequence[Dict[str, Any]]) -> Tuple[str, str, List[str]]:
    """从 Bangumi 角色 infobox 提取 (中文名, 性别, 别名列表)。"""
    zh_name = ""
    gender = ""
    aliases: List[str] = []
    tw_name = ""
    for item in infobox or []:
        key = str(item.get("key") or "").strip()
        val = item.get("value")
        if key in ("简体中文名", "中文名") and isinstance(val, str) and val.strip():
            zh_name = val.strip()
        elif key == "性别" and isinstance(val, str) and val.strip():
            gender = val.strip()
        elif key == "别名":
            if isinstance(val, str) and val.strip():
                aliases.append(val.strip())
            elif isinstance(val, list):
                for sub in val:
                    if not isinstance(sub, dict):
                        continue
                    k = str(sub.get("k") or "").strip()
                    v = str(sub.get("v") or "").strip()
                    if not v:
                        continue
                    if any(tag in k for tag in ("台", "港", "中文")):
                        if not tw_name and "台" in k:
                            tw_name = v
                        aliases.append(f"{k}:{v}" if k else v)
                    elif re.search(r"[\u4e00-\u9fff]", v) and not re.search(r"[\u3040-\u30ff]", v):
                        aliases.append(v)
    if not zh_name and tw_name:
        zh_name = tw_name
    return zh_name, gender, list(dict.fromkeys(aliases))


def _compact_gender(gender_raw: str) -> str:
    g = str(gender_raw or "").strip().lower()
    if g in ("female", "女", "女性"):
        return "女"
    if g in ("male", "男", "男性"):
        return "男"
    return ""


def _fetch_bgm_character_detail(
    char_item: Dict[str, Any],
    timeout: float = 10.0,
    proxies: Optional[Dict[str, str]] = None,
) -> Optional[GlossaryEntry]:
    cid = char_item.get("id")
    jp_name = str(char_item.get("name") or "").strip()
    relation = str(char_item.get("relation") or "").strip()
    if not cid or not jp_name:
        return None
    try:
        resp = _HTTP.get(f"{BGM_API_BASE}/characters/{cid}", timeout=timeout, proxies=proxies)
        if resp.status_code != 200:
            return None
        detail = resp.json()
    except Exception:      # noqa: BLE001
        return None

    zh_name, info_gender, aliases = _extract_bgm_infobox_fields(detail.get("infobox") or [])
    gender = _compact_gender(detail.get("gender") or info_gender)
    # 若 Bangumi 角色未填中文名但原名纯汉字，跳过猜测，交给后续中文维基或 LLM 对齐
    if not zh_name:
        return None

    note_parts = []
    if gender:
        note_parts.append(gender)
    if relation in ("主角", "配角"):
        note_parts.append(relation)
    return GlossaryEntry(
        src=jp_name,
        dst=zh_name,
        note="，".join(note_parts),
        source="web",
        aliases=aliases,
    )


def search_bangumi_subjects(
    queries: Sequence[str],
    *,
    limit: int = 5,
    timeout: float = 12.0,
    errors: Optional[List[str]] = None,
    proxy: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """按日文名/中文名搜索 Bangumi 漫画条目（type=1），v0 失败或无结果时回退旧搜索接口。"""
    clean_queries = [q.strip() for q in queries if q and q.strip()]
    if not clean_queries:
        return []

    proxies = _resolve_proxies(proxy)
    seen_ids = set()
    candidates: List[Dict[str, Any]] = []
    for query in clean_queries[:3]:
        try:
            resp = _HTTP.post(
                f"{BGM_API_BASE}/search/subjects",
                headers={"Content-Type": "application/json"},
                json={"keyword": query, "filter": {"type": [1]}},
                params={"limit": limit},
                timeout=timeout,
                proxies=proxies,
            )
            if resp.status_code != 200:
                msg = f"Bangumi v0 搜索返回 HTTP {resp.status_code}"
                logger.warning("%s (%s)", msg, query)
                if errors is not None:
                    errors.append(msg)
            else:
                for item in (resp.json().get("data") or []):
                    sid = item.get("id")
                    if not sid or sid in seen_ids:
                        continue
                    seen_ids.add(sid)
                    score = _title_match_score(clean_queries, item)
                    candidates.append({
                        "id": sid,
                        "name": str(item.get("name") or "").strip(),
                        "name_cn": str(item.get("name_cn") or "").strip(),
                        "summary": str(item.get("summary") or "").strip(),
                        "score": score,
                    })
        except Exception as err:      # noqa: BLE001
            msg = f"Bangumi 搜索连接异常: {type(err).__name__}: {err}"
            logger.warning("%s (%s)", msg, query)
            if errors is not None:
                errors.append(msg)

    # 若 v0 未搜到任何候选，回退 Bangumi 旧版公开搜索接口（部分条目/模糊词兼容性更好）
    if not candidates:
        from urllib.parse import quote
        for query in clean_queries[:2]:
            try:
                resp = _HTTP.get(
                    f"{BGM_LEGACY_SEARCH}/{quote(query, safe='')}",
                    params={"type": 1, "responseGroup": "small", "max_results": limit},
                    timeout=timeout,
                    proxies=proxies,
                )
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                for item in (payload.get("list") or []):
                    sid = item.get("id")
                    if not sid or sid in seen_ids:
                        continue
                    seen_ids.add(sid)
                    score = _title_match_score(clean_queries, item)
                    candidates.append({
                        "id": sid,
                        "name": str(item.get("name") or "").strip(),
                        "name_cn": str(item.get("name_cn") or "").strip(),
                        "summary": str(item.get("summary") or "").strip(),
                        "score": score,
                    })
            except Exception as err:      # noqa: BLE001
                logger.debug("Bangumi 旧接口搜索跳过 (%s): %s", query, err)

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates[:limit]


def fetch_bangumi_glossary(
    subject_id: int,
    *,
    max_characters: int = 16,
    timeout: float = 10.0,
    errors: Optional[List[str]] = None,
    proxy: Optional[str] = None,
) -> List[GlossaryEntry]:
    """拉取指定 Bangumi 条目的角色译名表。"""
    proxies = _resolve_proxies(proxy)
    try:
        resp = _HTTP.get(f"{BGM_API_BASE}/subjects/{int(subject_id)}/characters", timeout=timeout, proxies=proxies)
        if resp.status_code != 200:
            if errors is not None:
                errors.append(f"Bangumi 角色接口返回 HTTP {resp.status_code}")
            return []
        chars = resp.json()
        if not isinstance(chars, list):
            return []
    except Exception as err:      # noqa: BLE001
        msg = f"Bangumi 角色列表获取失败: {type(err).__name__}: {err}"
        logger.warning("%s (%s)", msg, subject_id)
        if errors is not None:
            errors.append(msg)
        return []

    # 优先主角与配角
    rel_rank = {"主角": 0, "配角": 1}
    chars.sort(key=lambda c: rel_rank.get(str(c.get("relation") or ""), 2))
    targets = chars[:max_characters]

    entries: List[GlossaryEntry] = []
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(targets)))) as pool:
        for entry in pool.map(lambda c: _fetch_bgm_character_detail(c, timeout=timeout, proxies=proxies), targets):
            if entry is not None:
                entries.append(entry)
    return entries


def _wiki_title_matches(page_title: str, queries: Sequence[str]) -> bool:
    """防止中文维基模糊搜索命中毫不相干的条目（例如搜『神隐乐园』命中『刺客聂隐娘』）。"""
    pt = _norm_title(re.sub(r"[（(][^）)]*[）)]", "", page_title or ""))
    if not pt:
        return False
    for q in queries:
        nq = _norm_title(q)
        if not nq:
            continue
        if nq == pt or nq in pt or pt in nq:
            return True
        # 至少有一半以上字符重叠
        overlap = sum(1 for ch in set(nq) if ch in pt)
        if len(nq) >= 3 and overlap / len(set(nq)) >= 0.7:
            return True
    return False


def fetch_zh_wiki_excerpt(
    queries: Sequence[str],
    *,
    timeout: float = 6.0,
    proxy: Optional[str] = None,
) -> Tuple[str, str]:
    """补充查询中文维基百科条目摘要/角色段落（带标题相关性校验，不通直接返回空）。"""
    clean_queries = [q.strip() for q in queries if q and q.strip()]
    proxies = _resolve_proxies(proxy)
    for query in clean_queries[:2]:
        try:
            r = _HTTP.get(
                WIKI_API_URL,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": 3,
                    "format": "json",
                },
                timeout=timeout,
                proxies=proxies,
            )
            if r.status_code != 200:
                continue
            hits = (r.json().get("query") or {}).get("search") or []
            matched_title = ""
            for hit in hits:
                cand_title = str(hit.get("title") or "")
                if _wiki_title_matches(cand_title, clean_queries):
                    matched_title = cand_title
                    break
            if not matched_title:
                continue
            r2 = _HTTP.get(
                WIKI_API_URL,
                params={
                    "action": "query",
                    "prop": "extracts",
                    "explaintext": 1,
                    "titles": matched_title,
                    "format": "json",
                },
                timeout=timeout,
                proxies=proxies,
            )
            if r2.status_code != 200:
                continue
            pages = (r2.json().get("query") or {}).get("pages") or {}
            for page in pages.values():
                extract = str(page.get("extract") or "").strip()
                if not extract:
                    continue
                intro = extract[:700]
                m = re.search(r"==\s*(?:登场人物|登場人物|主要角色|角色介绍|角色|人物)\s*==", extract)
                char_sec = extract[m.start():m.start() + 2400] if m else extract[700:2200]
                return matched_title, f"{intro}\n\n{char_sec}".strip()
        except Exception as err:      # noqa: BLE001
            logger.debug("中文维基查询跳过 (%s): %s", query, err)
    return "", ""


def _parse_json_array_from_llm(raw: str) -> List[Dict[str, Any]]:
    text = str(raw or "").strip()
    if not text:
        return []
    m = _CODE_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


def align_terms_with_web_context_via_llm(
    web_text: str,
    auto_entries: Sequence[GlossaryEntry],
    *,
    llm_call: Callable[[str, str], str],
) -> List[GlossaryEntry]:
    """让 LLM 严格基于已抓到的 Bangumi/维基原文提取或校准译名（禁止脱离资料编造）。"""
    if not web_text.strip():
        return []

    auto_lines = [f"- {e.src}（当前自动暂译：{e.dst}）" for e in auto_entries if e.src]
    auto_block = (
        "\n\n以下是漫画阅读时自动提取、尚待校准的日文词条，请优先在资料中找它们的标准译名：\n"
        + "\n".join(auto_lines)
        if auto_lines else ""
    )
    system_prompt = (
        "你是漫画术语校对助手。只能根据用户提供的权威联网资料提取「日文原文 → 中文译名」及简短备注。\n"
        "严格规则：\n"
        "1. 只能提取资料中明确出现对应关系的专有名词与人名，严禁脱离资料凭空编造；\n"
        "2. note 控制在 12 字以内，只写性别/身份/极简称呼关系（如「女，女主」「男，前辈」），不写长句；\n"
        "3. 只输出 JSON 数组：[{\"src\":\"日文原文\",\"dst\":\"中文译名\",\"note\":\"简注\"}]，无匹配则返回 []。"
    )
    user_prompt = f"联网资料：\n{web_text[:3000]}{auto_block}"
    raw = llm_call(system_prompt, user_prompt)
    results: List[GlossaryEntry] = []
    for item in _parse_json_array_from_llm(raw):
        src = str(item.get("src") or "").strip()
        dst = str(item.get("dst") or "").strip()
        note = str(item.get("note") or "").strip()[:24]
        if src and dst and len(src) <= 30 and len(dst) <= 30:
            results.append(GlossaryEntry(src=src, dst=dst, note=note, source="web"))
    return results


def search_terms_via_dedicated_llm(
    *,
    title_jp: str,
    title_zh: str,
    title_romaji: str,
    auto_entries: Sequence[GlossaryEntry],
    existing_web_or_manual: Sequence[GlossaryEntry],
    web_context: str = "",
    llm_call: Callable[[str, str], str],
) -> List[GlossaryEntry]:
    """调用用户配置的术语专用（支持联网搜索的）API 检索漫画官方/台版标准译名。"""
    title_parts = []
    if title_jp:
        title_parts.append(f"日文原名：{title_jp}")
    if title_zh:
        title_parts.append(f"中文名：{title_zh}")
    if title_romaji:
        title_parts.append(f"罗马音：{title_romaji}")
    if not title_parts:
        return []

    already_block = ""
    if existing_web_or_manual:
        already_lines = [f"- {e.src} → {e.dst}" for e in existing_web_or_manual if e.src]
        if already_lines:
            already_block = "\n\n以下条目此前已校验完成，请勿重复输出：\n" + "\n".join(already_lines[:50])

    auto_block = ""
    if auto_entries:
        auto_lines = [f"- {e.src}（当前暂译：{e.dst}）" for e in auto_entries if e.src]
        if auto_lines:
            auto_block = "\n\n以下是在阅读中自动追加、急需联网校准为官方/台版译名的日文词条：\n" + "\n".join(auto_lines[:40])

    ref_block = f"\n\n已查到的参考简介：\n{web_context[:1800]}" if web_context.strip() else ""

    system_prompt = (
        "你是日本漫画官方/台版译名检索助手。请利用你的联网搜索能力，检索该日本漫画的主要角色与专有名词的标准中文译名（优先官方/台版/Bangumi 常用译名）。\n"
        "严格要求：\n"
        "1. 必须先核实作品一致（切勿混淆同名或不同作品），如果网上找不到确切资料宁可返回 []，严禁凭空编造人名；\n"
        "2. 每条必须同时包含精确的日文原名 `src` 和中文译名 `dst`；\n"
        "3. `note` 控制在 12 字以内，只写性别/角色定位/极简称呼（如「女，主角」「男，前辈」）；\n"
        "4. 若有不同版本译名（如陆版/台版差异），可放在 `aliases` 字符串数组中；\n"
        "5. 只输出 JSON 数组：[{\"src\":\"日文原文\",\"dst\":\"中文译名\",\"note\":\"简注\",\"aliases\":[]}]。"
    )
    user_prompt = "目标漫画：\n" + "\n".join(title_parts) + ref_block + already_block + auto_block
    raw = llm_call(system_prompt, user_prompt)
    results: List[GlossaryEntry] = []
    for item in _parse_json_array_from_llm(raw):
        src = str(item.get("src") or "").strip()
        dst = str(item.get("dst") or "").strip()
        note = str(item.get("note") or "").strip()[:24]
        raw_aliases = item.get("aliases") or []
        aliases = [str(a).strip() for a in raw_aliases if str(a).strip()] if isinstance(raw_aliases, list) else []
        if src and dst and len(src) <= 30 and len(dst) <= 30:
            results.append(GlossaryEntry(src=src, dst=dst, note=note, source="web", aliases=aliases))
    return results


def lookup_web_glossary(
    *,
    title_jp: str = "",
    title_zh: str = "",
    title_romaji: str = "",
    existing: Optional[GlossaryStore] = None,
    subject_id: Optional[int] = None,
    skip_updated: bool = True,
    llm_call: Optional[Callable[[str, str], str]] = None,
    dedicated_search_llm: bool = False,
    proxy: Optional[str] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """详情页主动触发的联网查译名：Bangumi 优先 + 维基补充 +（可选）术语专用搜索 API 检索与校准。"""
    existing_store = parse_glossary(existing)
    if cancel_check and cancel_check():
        return {"store": existing_store, "chosen": None, "candidates": [], "sources_used": [], "errors": [], "stats": {}}
    queries = [q for q in (title_jp, title_zh, title_romaji) if q and q.strip()]
    errors: List[str] = []
    proxies = _resolve_proxies(proxy)

    candidates: List[Dict[str, Any]] = []
    chosen: Optional[Dict[str, Any]] = None
    if subject_id:
        try:
            r = _HTTP.get(f"{BGM_API_BASE}/subjects/{int(subject_id)}", timeout=10.0, proxies=proxies)
            if r.status_code == 200:
                s = r.json()
                chosen = {
                    "id": s.get("id"),
                    "name": str(s.get("name") or "").strip(),
                    "name_cn": str(s.get("name_cn") or "").strip(),
                    "summary": str(s.get("summary") or "").strip(),
                    "score": 1.0,
                }
                candidates = [chosen]
            else:
                errors.append(f"Bangumi 条目接口返回 HTTP {r.status_code}")
        except Exception as err:      # noqa: BLE001
            msg = f"读取指定 Bangumi 条目失败: {type(err).__name__}: {err}"
            logger.warning(msg)
            errors.append(msg)
    else:
        candidates = search_bangumi_subjects(queries, errors=errors, proxy=proxy)
        if candidates and candidates[0]["score"] >= 0.55:
            chosen = candidates[0]

    web_entries: List[GlossaryEntry] = []
    sources_used: List[str] = []
    if cancel_check and cancel_check():
        return {"store": existing_store, "chosen": chosen, "candidates": candidates, "sources_used": sources_used, "errors": errors, "stats": {}}
    if chosen and chosen.get("id"):
        bgm_entries = fetch_bangumi_glossary(int(chosen["id"]), errors=errors, proxy=proxy)
        if bgm_entries:
            web_entries.extend(bgm_entries)
            sources_used.append(f"Bangumi（{chosen['name_cn'] or chosen['name']}）")

    if cancel_check and cancel_check():
        return {"store": existing_store, "chosen": chosen, "candidates": candidates, "sources_used": sources_used, "errors": errors, "stats": {}}
    # 仅在 Bangumi 没查到角色，或存在待校准的 auto 条目时，补充查中文维基
    auto_pending = [e for e in existing_store.entries if e.source == "auto"]
    already_locked = [e for e in existing_store.entries if e.source in ("manual", "web")]
    wiki_title = ""
    wiki_excerpt = ""
    if not web_entries or auto_pending:
        wiki_queries = []
        if chosen and chosen.get("name_cn"):
            wiki_queries.append(chosen["name_cn"])
        if title_zh:
            wiki_queries.append(title_zh)
        if title_jp:
            wiki_queries.append(title_jp)
        wiki_title, wiki_excerpt = fetch_zh_wiki_excerpt(wiki_queries, proxy=proxy)
        if wiki_excerpt:
            sources_used.append(f"中文维基（{wiki_title}）")

    web_context_parts = []
    if chosen and chosen.get("summary"):
        web_context_parts.append(f"作品简介（{chosen['name']} / {chosen['name_cn']}）：\n{chosen['summary']}")
    if wiki_excerpt:
        web_context_parts.append(f"中文维基条目（{wiki_title}）：\n{wiki_excerpt}")

    if llm_call is not None and not (cancel_check and cancel_check()):
        if dedicated_search_llm:
            # 用户启用了专门的联网搜索术语 API：即使 Bangumi 没查到也能直接联网检索并校准新增条目
            try:
                searched = search_terms_via_dedicated_llm(
                    title_jp=(chosen.get("name") if chosen else "") or title_jp,
                    title_zh=(chosen.get("name_cn") if chosen else "") or title_zh,
                    title_romaji=title_romaji,
                    auto_entries=auto_pending,
                    existing_web_or_manual=already_locked if skip_updated else [],
                    web_context="\n\n".join(web_context_parts),
                    llm_call=llm_call,
                )
                if searched:
                    sources_used.append("专用联网术语API")
                    seen_web = {_norm_key(e.src) for e in web_entries}
                    for item in searched:
                        if _norm_key(item.src) not in seen_web:
                            web_entries.append(item)
                            seen_web.add(_norm_key(item.src))
            except Exception as err:      # noqa: BLE001
                msg = f"专用术语 API 调用失败: {type(err).__name__}: {err}"
                logger.warning(msg)
                errors.append(msg)
        elif web_context_parts and (not web_entries or auto_pending):
            try:
                aligned = align_terms_with_web_context_via_llm(
                    "\n\n".join(web_context_parts),
                    auto_pending,
                    llm_call=llm_call,
                )
                seen_web = {_norm_key(e.src) for e in web_entries}
                for item in aligned:
                    if _norm_key(item.src) not in seen_web:
                        web_entries.append(item)
                        seen_web.add(_norm_key(item.src))
            except Exception as err:      # noqa: BLE001
                logger.warning("联网资料对齐阶段跳过: %s", err)

    merged, stats = merge_glossary_entries(
        existing_store, web_entries, mode="web_sync", skip_updated=skip_updated
    )
    if chosen and chosen.get("id"):
        merged.web_subject = {
            "id": chosen["id"],
            "name": chosen.get("name") or "",
            "name_cn": chosen.get("name_cn") or "",
        }
    return {
        "store": merged,
        "stats": stats,
        "chosen": chosen,
        "candidates": candidates,
        "web_entries": web_entries,
        "sources_used": sources_used,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 每话翻完静默增量提取（绝不联网，仅锚定本话真实 OCR 原文与译文）
# ---------------------------------------------------------------------------

def _is_valid_auto_term(src: str, dst: str, kind: str, chapter_jp_norm: str) -> bool:
    """严格过滤每话自动提取候选词，防止日常词/吐槽组合词污染术语表。"""
    s = src.strip()
    d = dst.strip()
    if len(s) < 2 or len(s) > 20 or not d or len(d) > 20:
        return False
    # 必须真实出现在本话日文 OCR 文本中，杜绝模型凭空脑补
    if _norm_key(s) not in chapter_jp_norm:
        return False
    if s in _GENERIC_STOPWORDS or d in _GENERIC_STOPWORDS:
        return False
    # 非人名时，严禁收集「日文=中文」完全同形的常见词（如 出界 → 出界）以及普通组合词后缀（如 嫁担当）
    if kind != "person":
        if _norm_key(s) == _norm_key(d):
            return False
        if any(s.endswith(suf) or d.endswith(suf) for suf in _NON_PROPER_SUFFIXES):
            return False
    return True


def _split_dialogue_chunks(
    pairs: Sequence[Tuple[str, str]],
    max_pairs_per_chunk: int = 160,
    max_chars_per_chunk: int = 5500,
) -> List[List[Tuple[str, str]]]:
    """按对话条数与字符预算分段，避免 200 页单行本截断漏提或超过中小模型上下文窗口。"""
    chunks: List[List[Tuple[str, str]]] = []
    cur: List[Tuple[str, str]] = []
    cur_chars = 0
    for s, d in pairs:
        line_len = len(s) + len(d) + 4
        if cur and (len(cur) >= max_pairs_per_chunk or cur_chars + line_len > max_chars_per_chunk):
            chunks.append(cur)
            cur = []
            cur_chars = 0
        cur.append((s, d))
        cur_chars += line_len
    if cur:
        chunks.append(cur)
    return chunks


def extract_chapter_glossary_incremental(
    dialogue_pairs: Sequence[Tuple[str, str]],
    existing: Any,
    *,
    llm_call: Callable[[str, str], str],
    max_pairs: int = 160,
    max_chars_per_chunk: int = 5500,
    max_new_per_chapter: int = 5,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Tuple[GlossaryStore, Dict[str, List[str]]]:
    """根据本话/整卷实际翻译过的 (OCR原文, 译文) 严格增量抽取新出现的人名与核心专名（宁缺毋滥）。

    普通单话（≤160 气泡 / 5500 字）仅发 1 次请求；200 页整卷单行本自动分段滚动提取，
    前一段新抽出的人名立即并入下一段的「已有术语表」，既不截断后半卷，也不爆小模型上下文。
    """
    current_store = parse_glossary(existing)
    clean_pairs = []
    for src, dst in dialogue_pairs or ():
        s = str(src or "").strip()
        d = str(dst or "").strip()
        if len(s) >= 2 and d and not d.startswith("【翻译失败】") and s != d:
            clean_pairs.append((s, d))
    if len(clean_pairs) < 2:
        return current_store, {"added": [], "calibrated": [], "skipped": []}

    system_prompt = (
        "你是极度克制的漫画人名与核心专名提取助手。请遵循「宁缺毋滥」原则，从本段对话中**只提取真正需要跨话统一译法的词**：\n"
        "【允许提取】\n"
        "1. `person`（最优先）：新登场的人物姓名、姓氏或固定昵称（如 日下ハナ → 日下花、黒戸 → 黑户）；\n"
        "2. `proper_noun`（极少）：仅限反复出现且易译错的作品专属虚构专名（如虚构学校全称、独特招式/组织名）。\n"
        "【严禁提取】\n"
        "- 任何普通日常词汇、动词、形容词、体育/生活术语（如「出界」「学校」「部活」）；\n"
        "- 任何吐槽/临时组合词或普通身份称谓（如「嫁担当」「先生」「先輩」「委員長」「理事長」「お母さん」）；\n"
        "- 「已有术语表」里已出现的词条，以及日文和中文完全同形的普通汉字词。\n"
        "【输出格式】\n"
        "- `src` 必须是本段日文原文里真实出现的精确片段；`note` 限 12 字以内，仅写从本段能明确看出的性别或简短称呼关系，不确定就留空；\n"
        "- 只输出 JSON 数组：[{\"src\":\"...\",\"dst\":\"...\",\"type\":\"person\",\"note\":\"...\"}]；没有新人物或核心专名就直接输出 []。"
    )

    chunks = _split_dialogue_chunks(
        clean_pairs,
        max_pairs_per_chunk=max(10, int(max_pairs or 160)),
        max_chars_per_chunk=max(500, int(max_chars_per_chunk or 5500)),
    )
    total_stats: Dict[str, List[str]] = {"added": [], "calibrated": [], "skipped": []}

    for chunk in chunks:
        if cancel_check and cancel_check():
            break
        existing_lines = [
            f"- {e.src} → {e.dst}" for e in current_store.entries if e.src or e.dst
        ]
        existing_block = "\n".join(existing_lines[-100:]) if existing_lines else "（暂无）"
        dialogue_lines = [f"{s} | {d}" for s, d in chunk]
        chunk_jp_norm = _norm_key("".join(s for s, _d in chunk))

        user_prompt = (
            f"【已有术语表】\n{existing_block}\n\n"
            f"【本段对话（日文 | 中文）】\n" + "\n".join(dialogue_lines)
        )
        raw = llm_call(system_prompt, user_prompt)
        candidates: List[Tuple[int, GlossaryEntry]] = []
        for item in _parse_json_array_from_llm(raw):
            src = str(item.get("src") or "").strip()
            dst = str(item.get("dst") or "").strip()
            note = str(item.get("note") or "").strip()[:24]
            kind = str(item.get("type") or "proper_noun").strip().lower()
            if kind not in ("person", "proper_noun"):
                kind = "proper_noun"
            if not _is_valid_auto_term(src, dst, kind, chunk_jp_norm):
                continue
            priority = 0 if kind == "person" else 1
            candidates.append((priority, GlossaryEntry(src=src, dst=dst, note=note, source="auto")))

        candidates.sort(key=lambda pair: pair[0])
        incoming = [entry for _prio, entry in candidates[:max_new_per_chapter]]
        current_store, chunk_stats = merge_glossary_entries(current_store, incoming, mode="auto_append")
        for k in ("added", "calibrated", "skipped"):
            total_stats[k].extend(chunk_stats.get(k) or [])

    return current_store, total_stats
