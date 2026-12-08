"""结构化术语表、优先级合并、每话静默增量提取与 Prompt 格式化单元测试（不依赖网络/真实 API）。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.saber.glossary import (
    GlossaryEntry,
    GlossaryStore,
    align_terms_with_web_context_via_llm,
    extract_chapter_glossary_incremental,
    format_glossary_for_prompt,
    merge_glossary_entries,
    parse_glossary,
    serialize_glossary,
)


def test_parse_legacy_plain_text_and_json_roundtrip():
    legacy = "桃香\n黒戸=黑户（男，内向）\nフリーレン -> 芙莉莲\n"
    store = parse_glossary(legacy)
    assert len(store.entries) == 3
    assert store.entries[0].src == "" and store.entries[0].dst == "桃香" and store.entries[0].source == "manual"
    assert store.entries[1].src == "黒戸" and store.entries[1].dst == "黑户" and store.entries[1].note == "男，内向"
    assert store.entries[2].src == "フリーレン" and store.entries[2].dst == "芙莉莲"

    dumped = serialize_glossary(store)
    reloaded = parse_glossary(dumped)
    assert [(e.src, e.dst, e.note, e.source) for e in reloaded.entries] == [
        (e.src, e.dst, e.note, e.source) for e in store.entries
    ]


def test_format_glossary_for_prompt_outputs_jp_to_zh_and_soft_tone_guidance():
    store = GlossaryStore(entries=[
        GlossaryEntry(src="フリーレン", dst="芙莉莲", note="女，淡然克制", source="web"),
        GlossaryEntry(src="フェルン", dst="菲伦", note="女，用敬语", source="manual"),
    ])
    block = format_glossary_for_prompt(store)
    assert "フリーレン → 芙莉莲（女，淡然克制）" in block
    assert "フェルン → 菲伦（女，用敬语）" in block
    assert "只有中文" not in block
    assert "忠于当前气泡的日文原语气" in block


def test_merge_auto_append_never_overwrites_existing():
    existing = GlossaryStore(entries=[
        GlossaryEntry(src="桃香", dst="桃香", note="女", source="manual"),
        GlossaryEntry(src="黒戸", dst="黑户", note="男", source="web"),
        GlossaryEntry(src="学園", dst="学园", note="", source="auto"),
    ])
    incoming = [
        GlossaryEntry(src="桃香", dst="桃子", note="错改", source="auto"),
        GlossaryEntry(src="黒戸", dst="黑门", note="错改", source="auto"),
        GlossaryEntry(src="学園", dst="学院", note="", source="auto"),
        GlossaryEntry(src="理事長", dst="理事长", note="男", source="auto"),
    ]
    merged, stats = merge_glossary_entries(existing, incoming, mode="auto_append")
    by_src = {e.src: e for e in merged.entries}
    assert by_src["桃香"].dst == "桃香" and by_src["桃香"].source == "manual"
    assert by_src["黒戸"].dst == "黑户" and by_src["黒戸"].source == "web"
    assert by_src["学園"].dst == "学园" and by_src["学園"].source == "auto"
    assert by_src["理事長"].dst == "理事长" and by_src["理事長"].source == "auto"
    assert len(stats["added"]) == 1 and len(stats["skipped"]) == 3


def test_merge_web_sync_skips_updated_and_calibrates_new_auto_entries():
    # 模拟真实用户流程：
    # 1) 之前联网更新过 B(web)，手动改过 A(manual)
    # 2) 翻译了几话后自动追加了 C(auto) 和 姓氏片段 D(auto)
    existing = GlossaryStore(entries=[
        GlossaryEntry(src="フリーレン", dst="我的自定义芙莉莲", note="手改", source="manual"),
        GlossaryEntry(src="フェルン", dst="菲伦", note="女", source="web"),
        GlossaryEntry(src="ヒンメル", dst="辛美尔暂译", note="", source="auto"),
        GlossaryEntry(src="黒戸", dst="黑门", note="", source="auto"),
    ])
    incoming = [
        GlossaryEntry(src="フリーレン", dst="芙莉莲", note="女", source="web"),
        GlossaryEntry(src="フェルン", dst="费伦新版", note="女，配角", source="web"),
        GlossaryEntry(src="ヒンメル", dst="欣梅尔", note="男，主角", source="web", aliases=["台版:欣梅尔"]),
        GlossaryEntry(src="黒戸 太郎", dst="黑户 太郎", note="男", source="web"),
        GlossaryEntry(src="アウラ", dst="阿乌拉", note="女", source="web"),
    ]

    # 默认勾选 skip_updated=True：跳过 manual 和旧 web，校准 auto，追加新 web
    merged, stats = merge_glossary_entries(existing, incoming, mode="web_sync", skip_updated=True)
    by_src = {e.src: e for e in merged.entries}
    assert by_src["フリーレン"].dst == "我的自定义芙莉莲" and by_src["フリーレン"].source == "manual"
    assert by_src["フェルン"].dst == "菲伦", "已联网更新过的条目在 skip_updated=True 时不应被覆盖"
    assert by_src["ヒンメル"].dst == "欣梅尔" and by_src["ヒンメル"].source == "web"
    assert by_src["黒戸"].dst == "黑户" and by_src["黒戸"].source == "web", "姓氏 auto 条目应按全名分段校准"
    assert by_src["アウラ"].dst == "阿乌拉" and by_src["アウラ"].source == "web"
    assert len(stats["calibrated"]) == 2
    assert len(stats["added"]) >= 1

    # 取消勾选 skip_updated=False：允许刷新旧 web，但 manual 仍然保护
    merged2, _ = merge_glossary_entries(existing, incoming, mode="web_sync", skip_updated=False)
    by_src2 = {e.src: e for e in merged2.entries}
    assert by_src2["フリーレン"].dst == "我的自定义芙莉莲" and by_src2["フリーレン"].source == "manual"
    assert by_src2["フェルン"].dst == "费伦新版"


def test_extract_chapter_glossary_incremental_parses_llm_json_and_merges():
    existing = GlossaryStore(entries=[
        GlossaryEntry(src="桃香", dst="桃香", note="女", source="web"),
    ])

    def fake_llm(sys_p, user_p):
        assert "桃香 → 桃香" in user_p
        return '```json\n[{"src":"桃香","dst":"桃子","note":""},{"src":"黒戸","dst":"黑户","note":"男，礼貌"}]\n```'

    pairs = [("桃香さん、おはよう", "桃香，早上好"), ("黒戸くんは優しいね", "黑户同学真温柔呢")]
    merged, stats = extract_chapter_glossary_incremental(pairs, existing, llm_call=fake_llm)
    by_src = {e.src: e for e in merged.entries}
    assert by_src["桃香"].dst == "桃香" and by_src["桃香"].source == "web"
    assert by_src["黒戸"].dst == "黑户" and by_src["黒戸"].source == "auto" and by_src["黒戸"].note == "男，礼貌"
    assert stats["added"] == ["黒戸 → 黑户"]


def test_align_terms_with_web_context_via_llm_grounds_in_web_text():
    seen = {}

    def fake_llm(sys_p, user_p):
        seen["sys"] = sys_p
        seen["user"] = user_p
        return '[{"src":"ヒンメル","dst":"欣梅尔","note":"男，勇者"}]'

    auto_items = [GlossaryEntry(src="ヒンメル", dst="辛美尔", source="auto")]
    res = align_terms_with_web_context_via_llm("登场人物：欣梅尔（ヒンメル），勇者。", auto_items, llm_call=fake_llm)
    assert "严禁脱离资料凭空编造" in seen["sys"]
    assert "ヒンメル" in seen["user"]
    assert len(res) == 1 and res[0].dst == "欣梅尔" and res[0].source == "web"


def test_wiki_title_matches_rejects_unrelated_articles():
    from core.saber.glossary import _wiki_title_matches

    assert _wiki_title_matches("刺客聶隱娘", ["神隐乐园", "Kamigakushi no Rakuen"]) is False
    assert _wiki_title_matches("神隐的乐园", ["神隐乐园"]) is True
    assert _wiki_title_matches("葬送的芙莉莲 (漫画)", ["葬送的芙莉莲"]) is True


def test_search_terms_via_dedicated_llm_parses_aliases_and_passes_auto_terms():
    from core.saber.glossary import search_terms_via_dedicated_llm

    captured = {}

    def fake_llm(sys_p, user_p):
        captured["sys"] = sys_p
        captured["user"] = user_p
        return (
            '[{"src":"黒戸日向","dst":"黑户日向","note":"男，主角","aliases":["台版:黑户日向"]},'
            '{"src":"鎌ヶ谷桃香","dst":"镰谷桃香","note":"女，直爽","aliases":[]}]'
        )

    res = search_terms_via_dedicated_llm(
        title_jp="神隠しの楽園",
        title_zh="神隐乐园",
        title_romaji="Kamigakushi no Rakuen",
        auto_entries=[GlossaryEntry(src="黒戸", dst="黑门", source="auto")],
        existing_web_or_manual=[GlossaryEntry(src="白井下月", dst="白井下月", source="web")],
        llm_call=fake_llm,
    )
    assert "白井下月 → 白井下月" in captured["user"], "已校验条目应提示跳过"
    assert "黒戸（当前暂译：黑门）" in captured["user"], "新增 auto 词条应送去校准"
    assert len(res) == 2
    assert res[0].dst == "黑户日向" and res[0].aliases == ["台版:黑户日向"]


def test_extract_chapter_glossary_filters_junk_words_and_keeps_names():
    def noisy_llm(_sys_p, _user_p):
        return (
            '['
            '{"src":"日下ハナ","dst":"日下花","type":"person","note":"女"},'
            '{"src":"出界","dst":"出界","type":"proper_noun","note":""},'
            '{"src":"嫁担当","dst":"新娘担当","type":"proper_noun","note":""},'
            '{"src":"先輩","dst":"前辈","type":"proper_noun","note":""},'
            '{"src":"不存在的人","dst":"脑补人物","type":"person","note":""}'
            ']'
        )

    pairs = [
        ("日下ハナって知ってる？", "你认识日下花吗？"),
        ("ボールが出界した！嫁担当だね先輩", "球出界了！你是新娘担当吧前辈"),
    ]
    merged, stats = extract_chapter_glossary_incremental(pairs, GlossaryStore(), llm_call=noisy_llm)
    assert [(e.src, e.dst) for e in merged.entries] == [("日下ハナ", "日下花")], \
        f"应只保留真实人名并滤掉杂词，实际 {merged.entries}"
    assert stats["added"] == ["日下ハナ → 日下花"]


def test_normalize_proxy_url():
    from core.saber.glossary import normalize_proxy_url

    assert normalize_proxy_url("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert normalize_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert normalize_proxy_url("socks5://127.0.0.1:1080") == "socks5://127.0.0.1:1080"
    assert normalize_proxy_url("   ") == ""


def test_extract_chapter_glossary_chunks_large_tankobon_without_truncating():
    # 模拟 200 页单行本：前半段出现「太郎」，最后几页出现「花子」
    pairs = [(f"太郎は{i}ページ目で走った", f"太郎在第{i}页跑了起来") for i in range(1, 22)]
    pairs += [(f"花子は{i}ページ目で笑った", f"花子在第{i}页笑了") for i in range(180, 201)]

    calls = []

    def chunk_llm(_sys_p, user_p):
        calls.append(user_p)
        if "太郎" in user_p and "花子" not in user_p:
            return '[{"src":"太郎","dst":"太郎","type":"person","note":"男"}]'
        if "花子" in user_p:
            # 验证第一段抽到的太郎已经滚动进入第二段的已有术语表
            assert "太郎 → 太郎" in user_p
            return '[{"src":"太郎","dst":"太郎","type":"person","note":"男"},{"src":"花子","dst":"花子","type":"person","note":"女"}]'
        return "[]"

    merged, stats = extract_chapter_glossary_incremental(
        pairs, GlossaryStore(), llm_call=chunk_llm, max_pairs=20, max_chars_per_chunk=600
    )
    assert len(calls) >= 2, f"长卷应分段发送多次请求，实际 {len(calls)} 次"
    assert [(e.src, e.dst) for e in merged.entries] == [("太郎", "太郎"), ("花子", "花子")]
    assert stats["added"] == ["太郎 → 太郎", "花子 → 花子"]


def _run_all():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  [PASS] {test.__name__}")
        except AssertionError as error:
            failed += 1
            print(f"  [FAIL] {test.__name__}: {error}")
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f"  [ERROR] {test.__name__}: {type(error).__name__}: {error}")
    print(f"\n{len(tests) - failed}/{len(tests)} 项通过")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
