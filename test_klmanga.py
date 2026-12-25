# -*- coding: utf-8 -*-
"""klmanga 爬虫自检脚本。

用法:
    python test_klmanga.py          # 只跑离线解析测试（不联网）
    python test_klmanga.py --live   # 额外跑联网测试：域名自适应 / 章节列表 / 真实下载

这台站点的域名后缀和页面结构一直在变，改动 fast_scrapers.py 后建议跑一遍
（尤其是 --live），确认域名自适应和图片解码链路都还通。
"""
import os
import shutil
import sys
import time
import logging

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fast_scrapers import KlMangaFastScraper  # noqa: E402

PASS = "PASS"
FAIL = "FAIL"
_results = []
logger = logging.getLogger(__name__)


def check(name, got, expect):
    ok = got == expect
    _results.append(ok)
    logger.info("  [%s] %s" % (PASS if ok else FAIL, name))
    if not ok:
        logger.info("         got   : %r" % (got,))
        logger.info("         expect: %r" % (expect,))
    return ok


def check_true(name, value):
    return check(name, bool(value), True)


def offline_tests(scraper):
    logger.info("\n== 新版页面（主题全局对象 zing + $.ajax 解码脚本）")
    new_page = """
    <script id="custom.js-js-extra">
    var zing = {"home_url":"https://klmanga.work","ajax_url":"https://klmanga.work/wp-admin/admin-ajax.php","nonce":"b24fee21ef"};
    </script>
    <script>jQuery(function($){ $.ajax({ type:"POST", url:"https://sowve.com/x", data:{ action:'z_do_ajax',
      _action:'track_page_visit', visit_count:'pageVisit' }, dataType:"json" }); });</script>
    <div class="z_content"></div>
    <script>jQuery(function($){ $.ajax({ type:"POST", url: zing.ajax_url, data:{ action:'z_do_ajax',
      _action:'decode_images', reading_chapter: 906297, img_index: img_index,
      content: $('.z_content').html() }, dataType:"json" }); });</script>
    """
    ajax_url, template, nonce = scraper._build_decode_request(new_page)
    check("ajax_url", ajax_url, "https://klmanga.work/wp-admin/admin-ajax.php")
    check("nonce", nonce, "b24fee21ef")
    check("_action（不能误用统计请求）", template.get("_action"), "decode_images")
    check("reading_chapter", template.get("reading_chapter"), "906297")
    payload = scraper._build_round_payload(template, nonce, 3, "<img/>")
    check("img_index 变量被替换", payload.get("img_index"), "3")
    check("content 变量被替换", payload.get("content"), "<img/>")

    logger.info("\n== 旧版页面（nonce_a + reading_chapter）")
    legacy = """
    <script>var foo = {"nonce_a":"deadbeef01",
      "ajax_url":"https:\\/\\/klmanga.work\\/wp-admin\\/admin-ajax.php"};</script>
    <script>reading_chapter: 123456</script>
    """
    ajax_url, template, nonce = scraper._build_decode_request(legacy)
    check("ajax_url", ajax_url, "https://klmanga.work/wp-admin/admin-ajax.php")
    payload = scraper._build_round_payload(template, nonce, 0, "")
    check("nonce_a 保留", payload.get("nonce_a"), "deadbeef01")
    check("_action", payload.get("_action"), "decode_images")

    logger.info("\n== 旧版 decode_images_g（p + chapter_id）")
    legacy_g = """
    <script>var g = {"nonce_a":"cafe01",
      "ajax_url":"https://klmanga.work/wp-admin/admin-ajax.php"};
      var d = { p: 7, chapter_id: 'ab-12' };</script>
    """
    _ajax_url, template, nonce = scraper._build_decode_request(legacy_g)
    payload = scraper._build_round_payload(template, nonce, 0, "")
    check("_action", payload.get("_action"), "decode_images_g")
    check("p", payload.get("p"), "7")
    check("chapter_id", payload.get("chapter_id"), "ab-12")

    logger.info("\n== 完全陌生的页面（应退回空模板，由兜底逻辑处理）")
    _ajax_url, template, _nonce = scraper._build_decode_request("<html><body>nothing here</body></html>")
    check("template 为空", template, {})

    logger.info("\n== 镜像域名把路径吞掉时能被识别")
    cases = [
        ("https://klmanga.voto/a/b/chapter-372/", "https://klmanga.work/", False),
        ("https://klmanga.cam/a/b/chapter-372/", "https://klmanga.work/a/b/chapter-372/", True),
        ("https://klmanga.work/?s=abc", "https://klmanga.work/?s=abc", True),
        ("https://klmanga.work/a/Chapter-372/", "https://klmanga.work/a/chapter-372/", True),
    ]
    for requested, final, expect in cases:
        check("路径保留判断 %s" % requested[:46], scraper._path_target_preserved(requested, final), expect)

    logger.info("\n== 图片地址清洗 / 提取")
    check("转义斜杠 + 空格",
          scraper._clean_image_url("https:\\/\\/p1.pubg-img.si:183\\/d\\/x\\/merged_Chapter 204.jpg"),
          "https://p1.pubg-img.si:183/d/x/merged_Chapter%20204.jpg")
    check("协议相对地址", scraper._clean_image_url("//cdn.example.com/a/1.jpg"),
          "https://cdn.example.com/a/1.jpg")
    check("站内相对地址", scraper._clean_image_url("/wp-content/uploads/2020/12/2261.jpg"),
          "https://klmanga.work/wp-content/uploads/2020/12/2261.jpg")
    check("data URI 丢弃", scraper._clean_image_url("data:image/gif;base64,AAA"), "")
    check("主题图丢弃", scraper._clean_image_url(
        "https://klmanga.work/wp-content/themes/zing-92-klmanga/images/load2.gif"), "")
    check("logo 丢弃", scraper._clean_image_url("https://cdn.example.com/logo.png"), "")

    fragment = ('<img class=\'d-none\' data-src="https://cdn.example.com/a/1.jpg" src="data:image/gif;base64,x">'
                '<img src=\'https://cdn.example.com/a/2.jpg\'>'
                '<img data-lazy-src=https://cdn.example.com/a/3.webp>')
    check("懒加载属性优先", scraper._extract_image_urls(fragment),
          ["https://cdn.example.com/a/1.jpg", "https://cdn.example.com/a/2.jpg",
           "https://cdn.example.com/a/3.webp"])

    page = ('<html><body><div class="z_content"><img src="https://cdn.example.com/ch/1.jpg"></div>'
            '<div class="entry-content"><img src="https://klmanga.work/wp-content/uploads/2020/12/2261.jpg">'
            '</div></body></html>')
    check("正文兜底提取（过滤主题图）", scraper._fallback_images_from_page(page),
          ["https://cdn.example.com/ch/1.jpg", "https://klmanga.work/wp-content/uploads/2020/12/2261.jpg"])
    check("空 z_content 不误抓", scraper._fallback_images_from_page(
        '<html><body><div class="z_content"></div></body></html>'), [])

    logger.info("\n== 域名替换只作用于 klmanga 域名")
    check("旧域名 -> 当前域名",
          scraper._replace_host("https://klmanga.talk/a/b/", "klmanga.work"),
          "https://klmanga.work/a/b/")
    check("图片 CDN 不动",
          scraper._replace_host("https://p1.pubg-img.si:183/d/x/1.jpg", "klmanga.work"),
          "https://p1.pubg-img.si:183/d/x/1.jpg")
    check_true("候选域名都合法", all(scraper._is_klmanga_host(d) for d in scraper._candidate_domains()))


def live_tests(scraper, manga_url, chapter_keyword=None):
    logger.info("\n== 联网：域名自适应")
    scraper._ensure_domain()
    check_true("解析到可用域名 (%s)" % scraper.base_url, scraper._is_klmanga_host(scraper.base_domain))

    logger.info("\n== 联网：章节列表")
    started = time.time()
    chapters = scraper.get_chapters(manga_url)
    logger.info("  [INFO] 共 %d 章，用时 %.1fs" % (len(chapters), time.time() - started))
    check_true("章节列表非空", chapters)
    if not chapters:
        return
    check_true("章节链接都在当前域名上",
               all(scraper.base_domain in c["url"] for c in chapters))

    target = chapters[0]
    if chapter_keyword:
        target = next((c for c in chapters if chapter_keyword in c["title"]), chapters[0])
    logger.info("  [INFO] 测试下载: %s" % target["title"][:70])

    save_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_klmanga_selftest")
    shutil.rmtree(save_root, ignore_errors=True)
    started = time.time()
    ok, saved_path = scraper.download_chapter(save_root, "自检章节", target["url"],
                                              progress_callback=lambda c, t, m: logger.info("    " + m))
    files = sorted(os.listdir(saved_path)) if saved_path and os.path.isdir(saved_path) else []
    logger.info("  [INFO] 成功=%s 图片 %d 张，用时 %.1fs" % (ok, len(files), time.time() - started))
    check_true("下载成功", ok)
    check_true("落盘图片不为空", files)
    shutil.rmtree(save_root, ignore_errors=True)


def main():
    live = "--live" in sys.argv
    scraper = KlMangaFastScraper("klmanga.work")
    logger.info("初始域名: %s" % scraper.base_url)
    offline_tests(scraper)

    if live:
        manga_url = ("https://klmanga.cam/manga-raw/"
                     "%e3%82%aa%e3%82%bf%e3%82%af%e3%81%ab%e5%84%aa%e3%81%97%e3%81%84"
                     "%e3%82%ae%e3%83%a3%e3%83%ab%e3%81%af%e3%81%84%e3%81%aa%e3%81%84"
                     "%ef%bc%81%ef%bc%9f-raw-free/")
        live_tests(KlMangaFastScraper(), manga_url, chapter_keyword="372")
    else:
        logger.info("\n（跳过联网测试，加 --live 可跑完整链路）")

    total = len(_results)
    failed = _results.count(False)
    logger.info("\n===== %d/%d 项通过%s =====" % (total - failed, total, "" if not failed else "（有失败项）"))
    return 1 if failed else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
