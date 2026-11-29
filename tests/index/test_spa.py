"""BAC-250: SPA-style ZIMs (mindtouch2zim / youtube2zim) index their JSON sidecars."""
import json
from pathlib import Path

from libzim.writer import Creator, Hint, Item, StringProvider

from prometheus_index import extract, ops
from prometheus_index.config import Source, is_verified, source_id
from prometheus_index.engine import Log, Run, config_signature, source_signature
from prometheus_index.store import IndexStore

LOG = Log(None, echo=False)


class _Any(Item):
    def __init__(self, path, mimetype, data, title="", front=False):
        super().__init__()
        self._p, self._m, self._d, self._t, self._f = path, mimetype, data, title, front

    def get_path(self): return self._p
    def get_title(self): return self._t
    def get_mimetype(self): return self._m
    def get_contentprovider(self): return StringProvider(self._d)
    def get_hints(self): return {Hint.FRONT_ARTICLE: self._f}


def stub(title, target):
    return (f"<html><head><title>{title}</title><meta http-equiv=\"refresh\" "
            f"content=\"0;URL='../index.html#/{target}'\" /></head><body></body></html>")


def body(topic, n=8):
    return "".join(f"<p>{topic} section {i}: " + f"{topic} detail " * 30 + "</p>" for i in range(n))


def write_zim(env, name, scraper, items):
    z = env.root / "library" / name
    with Creator(str(z)).config_indexing(False, "en") as c:
        c.set_mainpath(items[0][0])
        c.add_metadata("Scraper", scraper)
        for p, m, d, t, f in items:
            c.add_item(_Any(p, m, d, t, f))
    (env.root / "run" / "verified" / (name + ".verified.json")).write_text(
        json.dumps({"filename": name, "size": z.stat().st_size}))
    s = Source(id=source_id(name), drive=env.root, zim=z)
    s.verified = is_verified(env.root, z)
    return s


def mindtouch(env, name="libretexts.org_en_test_2026-01.zim", topics=("osmosis", "mitosis", "enzymes")):
    items = [("index.html", "text/html", "<html><body><div id=app></div></body></html>", "Home", False),
             ("content/shared.json", "application/json",
              json.dumps({"pages": [{"id": str(10 + i), "title": t} for i, t in enumerate(topics)]}), "", False)]
    for i, t in enumerate(topics):
        items.append((f"index/page_{10 + i}", "text/html", stub(t.title(), f"Bookshelves/{t}"), t.title(), True))
        items.append((f"content/page_content_{10 + i}.json", "application/json",
                      json.dumps({"htmlBody": body(t)}), "", False))
    return write_zim(env, name, "mindtouch2zim v0.1.1", items)


def youtube(env, name="selfreliance_en_all_2026-09.zim"):
    vid = {"id": "abc", "title": "Changing Truck Oil",
           "description": "How to change the oil on a pickup truck yourself, step by step.",
           "chapterList": [{"title": "<Untitled Chapter 1>"}, {"title": "Locate the oil filter"}]}
    pl = {"title": "Beekeeping", "description": "All about keeping bees.",
          "videos": [{"title": "Three reasons to have three beehives"}]}
    items = [("index.html", "text/html", "<html><body><div id=app></div></body></html>", "Home", False),
             ("channel.json", "application/json", "{}", "", False),
             ("index/changing_truck_oil-abc", "text/html", stub("Changing Truck Oil", "watch/x"), "Oil", True),
             ("videos/changing_truck_oil-abc.json", "application/json", json.dumps(vid), "", False),
             ("index/beekeeping-BoTc", "text/html", stub("Beekeeping", "playlist/x"), "Bees", True),
             ("playlists/beekeeping-BoTc.json", "application/json", json.dumps(pl), "", False),
             ("videos/abc/video.webm", "video/webm", "\x1aE\xdf\xa3", "", False)]
    return write_zim(env, name, "youtube2zim 3.5.0", items)


def chunks_by_path(src):
    st = IndexStore(src.index_dir, readonly=True)
    try:
        return dict(st.db.execute("SELECT path,nrows FROM articles"))
    finally:
        st.close()


def test_stub_detection_and_html_v1_sees_nothing():
    s = stub("Natural Passive Immunity", "Bookshelves/x").encode()
    assert extract.is_refresh_stub(s)
    assert extract.html_to_text(s) == ""          # the original bug: empty body, title in <head>
    assert not extract.is_refresh_stub(b"<html><body><p>real page</p></body></html>")


def test_mindtouch_pages_index_sidecar_text(env):
    s = mindtouch(env)
    r = Run(s, "build", env.emb, env.settings, LOG).execute()
    assert r["status"] == "ok"
    n = chunks_by_path(s)
    for i in range(3):
        assert n[f"index/page_{10 + i}"] >= 3, n     # html-v1 alone gave 0
    st = IndexStore(s.index_dir, readonly=True)
    assert st.get("extractor") == extract.EXTRACTOR_VERSION + "+spa-v1-mindtouch"
    st.close()
    hits = ops.query([s], env.emb, "mitosis section 3 mitosis detail", k=3)
    assert hits and hits[0]["path"] == "index/page_11"
    assert "mitosis" in hits[0]["snippet"] and not hits[0]["stale"]
    v = ops.verify_source(s, config_signature(env.emb), emb=env.emb)
    assert v["state"] == "up to date" and not v["problems"]
    # (metadata entries such as "Scraper" are a separate, pre-existing quirk: the entry
    # iterator yields them but get_entry_by_path cannot, so they can show as "missing")
    assert not any("changed" in n for n in v["notes"]), v["notes"]
    assert v.get("self_retrieval", "0/0").split("/")[0] != "0"


def test_mindtouch_sidecar_edit_is_detected_by_update(env):
    s = mindtouch(env)
    Run(s, "build", env.emb, env.settings, LOG).execute()
    before = dict(IndexStore(s.index_dir, readonly=True).db.execute("SELECT path,hash FROM articles"))
    s = mindtouch(env, topics=("osmosis", "meiosis", "enzymes"))   # page_11 JSON changed only
    r = Run(s, "update", env.emb, env.settings, LOG).execute()
    assert r["status"] == "ok" and r["embedded_articles"] >= 1
    after = dict(IndexStore(s.index_dir, readonly=True).db.execute("SELECT path,hash FROM articles"))
    assert after["index/page_10"] == before["index/page_10"]
    assert after["index/page_11"] != before["index/page_11"]


def test_youtube_video_and_playlist_metadata_indexed(env):
    s = youtube(env)
    Run(s, "build", env.emb, env.settings, LOG).execute()
    n = chunks_by_path(s)
    assert n["index/changing_truck_oil-abc"] >= 1 and n["index/beekeeping-BoTc"] >= 1
    text, _ = text_of(s, "index/changing_truck_oil-abc")
    assert "pickup truck" in text and "Locate the oil filter" in text and "Untitled" not in text
    text, _ = text_of(s, "index/beekeeping-BoTc")
    assert "keeping bees" in text and "three beehives" in text


def text_of(s, path):
    from libzim.reader import Archive
    arc = Archive(str(s.zim))
    it = arc.get_entry_by_path(path).get_item()
    return extract.article_text(arc, extract.zim_layout(arc), path, it.mimetype, bytes(it.content))


def test_old_spa_index_flagged_for_rebuild_and_others_unchanged(env, monkeypatch):
    # An ordinary ZIM keeps the base extractor identity: no fleet-wide rebuild.
    plain = env.zim()
    Run(plain, "build", env.emb, env.settings, LOG).execute()
    assert IndexStore(plain.index_dir, readonly=True).get("extractor") == extract.EXTRACTOR_VERSION
    assert ops.classify(plain, config_signature(env.emb))[0] == "up to date"
    # A LibreTexts index built before the fix (base identity) shows model-mismatch.
    s = mindtouch(env)
    monkeypatch.setattr("prometheus_index.engine.zim_layout", lambda p: None)
    Run(s, "build", env.emb, env.settings, LOG).execute()
    monkeypatch.undo()
    assert ops.classify(s, config_signature(env.emb))[0] == "model-mismatch"
    r = Run(s, "update", env.emb, env.settings, LOG).execute()
    assert r["status"] == "model-mismatch"
    assert Run(s, "rebuild", env.emb, env.settings, LOG).execute()["status"] == "ok"
    assert ops.classify(s, config_signature(env.emb))[0] == "up to date"
    assert ops.classify(plain, config_signature(env.emb))[0] == "up to date"


def test_source_signature_swaps_only_extractor(env):
    base = config_signature(env.emb)
    swapped = source_signature(base, "X")
    assert swapped.split("|")[4] == "X" and swapped.split("|")[:4] == base.split("|")[:4]
    assert source_signature(None, "X") is None
