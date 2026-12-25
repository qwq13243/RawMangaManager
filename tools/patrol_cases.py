"""Stable work identities. Search order and redirected hosts are not identities."""
from urllib.parse import unquote, urlsplit

CASES = {
    "klmanga": [("フリーレン", "/manga-raw/葬送のフリーレン-raw-free/"),
                ("ワンピース", "/manga-raw/ワンピース-raw-free/"),
                ("呪術廻戦", "/manga-raw/呪術廻戦-raw-free/")],
    "nicomanga": [("フリーレン", "/manga36/a7755134.html"),
                  ("ワンピース", "/manga1842/0415bff0.html"), ("呪術廻戦", "/manga1841/d827d2bb.html")],
    "naverko": [("화산귀환", "/webtoon/list?titleId=769209"), ("신의 탑", "/webtoon/list?titleId=183559"),
                ("외모지상주의", "/webtoon/list?titleId=641253")],
    "bestChallenge": [("사랑", "/bestChallenge/list?titleId=" + i) for i in ("99746", "355992", "849645")],
    "challenge": [("사랑", "/challenge/list?titleId=" + i) for i in ("556118", "597425", "509153")],
    "weekday": [("", "")],
    "rawdevart": [("キングダム", "/g/ne" + i) for i in ("68", "857417", "860705")],
    "thirteendl": [("キングダム", "/dl/" + i + "/") for i in
                   ("キングダム--KINGDOM-", "キングダムオブザＺ", "キングダム-ハーツIII")],
    "mangazip": [("キングダム", "/archives/838027.html"), ("ワンピース", "/archives/823903.html"),
                 ("呪術廻戦", "/archives/750671.html")],
}


def source(case):
    return "naverko" if case in ("bestChallenge", "challenge", "weekday") else case


def select(rows, target):
    for rank, row in enumerate(rows, 1):
        url = urlsplit(row["url"])
        if unquote(url.path) + ("?" + url.query if url.query else "") == target:
            return rank, row
    raise ValueError("固定作品未命中")
