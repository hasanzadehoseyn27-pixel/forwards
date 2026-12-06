"""check_peer.py — چرا این کانال/گروه فوروارد نمی‌شود؟ (فقط می‌خواند، چیزی را تغییر نمی‌دهد)

استفاده (در پوشه‌ی پروژه، سرور 185، C:\\Projects\\k1ads):
    .venv\\Scripts\\python tools\\check_peer.py supergp44
    .venv\\Scripts\\python tools\\check_peer.py https://t.me/supergp44 --db data\\k1ads.sqlite3

خروجی در check-peer.txt نوشته می‌شود (UTF-8). با notepad بازش کن.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

TEHRAN = timezone(timedelta(hours=3, minutes=30))


def normalize_peer(value: str) -> str:
    v = value.strip().lower()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/", "@"):
        if v.startswith(prefix):
            v = v[len(prefix):]
    return v.strip("/")


def fmt(ts) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(int(ts), TEHRAN).strftime("%Y-%m-%d %H:%M:%S تهران")


def connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def report(conn: sqlite3.Connection, wanted: str, out: list[str]) -> None:
    add = out.append
    rows = [r for r in conn.execute("SELECT * FROM entities ORDER BY kind, id") if normalize_peer(str(r["peer"])) == wanted]
    if not rows:
        add(f"❌ «{wanted}» در لیست مبداها و مقصدها نیست.")
        similar = [
            r for r in conn.execute("SELECT * FROM entities ORDER BY kind, id")
            if wanted[:6] and wanted[:6] in normalize_peer(str(r["peer"]))
        ]
        if similar:
            add("   موارد شبیه (شاید یوزرنیم را متفاوت وارد کرده‌ای):")
            for r in similar:
                add(f"   - {r['kind']} #{r['id']} {r['peer']} فعال={r['enabled']}")
        add("   یعنی از پنل اضافه نشده، یا با یوزرنیم دیگری ثبت شده.")
        return

    for e in rows:
        eid, kind = int(e["id"]), e["kind"]
        label = "مبدا" if kind == "source" else "مقصد"
        add(f"=== {label} #{eid}  {e['peer']}  («{e['title']}») ===")
        add(f"فعال: {'بله' if e['enabled'] else 'خیر ❌'}    ثبت‌شده: {fmt(e['created_at'])}")
        verdicts: list[str] = []
        if not e["enabled"]:
            verdicts.append("خاموش است. موتور مبدایی را که روی تلگرام پیدا نشود (یوزرنیم عوض/حذف شده) خودش خاموش می‌کند.")

        link_table, col = ("group_sources", "source_id") if kind == "source" else ("group_destinations", "destination_id")
        groups = conn.execute(
            f"SELECT g.* FROM forward_groups g JOIN {link_table} l ON l.group_id=g.id WHERE l.{col}=? ORDER BY g.id",
            (eid,),
        ).fetchall()
        if not groups:
            add("گروه فوروارد: به هیچ گروهی وصل نیست ❌")
            verdicts.append(f"به هیچ گروه فورواردی وصل نیست؛ باید از پنل «افزودن {label} به گروه» بزنی.")
        for g in groups:
            h = conn.execute("SELECT * FROM group_health WHERE group_id=?", (g["id"],)).fetchone()
            mode = g["mode"] + (f" هر {int(g['interval_seconds']) // 60} دقیقه" if g["mode"] == "repeat" else "")
            add(f"گروه {g['id']} «{g['name']}»: {'روشن' if g['enabled'] else 'خاموش ❌'} | {mode}")
            if h and h["last_error"]:
                add(f"   آخرین خطا ({fmt(h['last_error_at'])}): {h['last_error']}")
            if h and h["last_success_at"]:
                add(f"   آخرین موفقیت: {fmt(h['last_success_at'])}")
            if kind == "source":
                st = conn.execute(
                    "SELECT * FROM group_source_state WHERE group_id=? AND source_id=?", (g["id"], eid)
                ).fetchone()
                add(f"   آخرین پیام خوانده‌شده: {st['last_message_id'] if st else 0} ({fmt(st['updated_at']) if st else '-'})")
        if groups and not any(g["enabled"] for g in groups):
            verdicts.append("همه‌ی گروه‌های وصل‌شده خاموش‌اند.")

        if kind == "destination" and table_exists(conn, "bot_membership"):
            mem = conn.execute("SELECT status, COUNT(*) n FROM bot_membership WHERE destination_id=? GROUP BY status", (eid,)).fetchall()
            summary = {m["status"]: m["n"] for m in mem}
            add(f"عضویت ربات‌ها (bot_membership): {summary or 'هیچ ردیفی نیست'}")
            for m in conn.execute(
                "SELECT bot_username, status, note FROM bot_membership WHERE destination_id=? AND status!='joined' ORDER BY status", (eid,)
            ).fetchall()[:10]:
                add(f"   - @{m['bot_username']}: {m['status']} {m['note'] or ''}")
            if not summary.get("joined"):
                verdicts.append(
                    "هیچ رباتی به‌عنوان «عضو» ثبت نشده، پس موتور با خود اکانت می‌فرستد و اگر اکانت عضو/مجاز نباشد خطا می‌گیرد. "
                    "اگر ربات‌ها را در گروه اضافه کرده‌ای باید ثبتشان کنی (bots-sync)؛ این همان کار دستی است."
                )

        if table_exists(conn, "send_jobs"):
            col2 = "source_id" if kind == "source" else "destination_id"
            st = conn.execute(f"SELECT status, COUNT(*) n FROM send_jobs WHERE {col2}=? GROUP BY status", (eid,)).fetchall()
            add(f"جاب‌های ارسال: {({s['status']: s['n'] for s in st}) or 'هیچ جابی ساخته نشده'}")
            if not st and kind == "source" and groups:
                verdicts.append("تا حالا هیچ پیامی از این مبدا وارد صف نشده: یا اکانت نمی‌تواند بخواندش، یا امروز پیامی نداشته/فیلتر شده.")
            errs = conn.execute(
                f"SELECT last_error, COUNT(*) n, MAX(updated_at) t FROM send_jobs WHERE {col2}=? AND last_error IS NOT NULL "
                "GROUP BY last_error ORDER BY t DESC LIMIT 5",
                (eid,),
            ).fetchall()
            for er in errs:
                add(f"   خطا ×{er['n']} (آخرین: {fmt(er['t'])}): {str(er['last_error'])[:200]}")

        if verdicts:
            add("")
            add("🔎 نتیجه:")
            for v in verdicts:
                add(f"   • {v}")
        add("")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("peer")
    ap.add_argument("--db", help="مسیر دیتابیس (پیش‌فرض: همه‌ی data/*.sqlite3)")
    args = ap.parse_args()
    wanted = normalize_peer(args.peer)
    dbs = [Path(args.db)] if args.db else sorted(Path("data").glob("*.sqlite3"))
    out: list[str] = [f"بررسی «{wanted}»  —  {datetime.now(TEHRAN).strftime('%Y-%m-%d %H:%M')} تهران", ""]
    if not dbs:
        out.append("هیچ فایل دیتابیسی در پوشه‌ی data پیدا نشد. این اسکریپت را داخل پوشه‌ی پروژه اجرا کن.")
    for path in dbs:
        out.append(f"##### {path}")
        try:
            report(connect_ro(path), wanted, out)
        except Exception as exc:  # noqa: BLE001
            out.append(f"خطا در خواندن: {exc}")
    Path("check-peer.txt").write_text("\n".join(out) + "\n", encoding="utf-8")
    print("نوشته شد: check-peer.txt")


if __name__ == "__main__":
    sys.exit(main())
