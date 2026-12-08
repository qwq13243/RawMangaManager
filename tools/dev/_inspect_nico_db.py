import sqlite3

conn = sqlite3.connect("manga_manager.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()

print("MANGA URLs:")
for row in cur.execute(
    "SELECT id, title_romaji, source_url FROM manga WHERE lower(source_url) LIKE '%nicomanga%' ORDER BY id DESC LIMIT 20"
).fetchall():
    print(dict(row))

print("\nCHAPTER URLs:")
for row in cur.execute(
    "SELECT id, manga_id, url, dl_url, source_site FROM chapters WHERE lower(source_site)='nicomanga' ORDER BY id DESC LIMIT 20"
).fetchall():
    print(dict(row))
