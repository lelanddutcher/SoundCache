"""Song names and sound prints: the helper's client, what its answers mean, and the library."""
import json
from pathlib import Path
import sys
import threading
import time

import pytest

from sound_vault.vault.metadata_io import read_json_lenient, update_json
from sound_vault.vault.soundprint import Relation, relation, same_groups, song_from_parts
from sound_vault.workers.songid import SongID, SongIDError

# Speaks the helper's language. A file named "loud…" is the song Loud; "deaf…" gets no answer.
FAKE = '''#!{python}
import json, os, sys
for line in sys.stdin:
    ask = json.loads(line)
    if ask["cmd"] == "read":
        name = os.path.basename(ask["path"])
        if name.startswith("die"):
            sys.exit(3)
        if ask.get("print"):
            open(ask["print"], "w").write(name)
        parts = []
        if ask["ask"]:
            for at in (0, 6):
                if name.startswith("deaf"):
                    parts.append({{"at": at, "error": "offline"}})
                else:
                    loud = {{"title": "Loud", "artist": "Band", "offset": 30 + at, "skew": 0}}
                    parts.append({{"at": at, "songs": [loud] if name.startswith("loud") else []}})
        print(json.dumps({{"seq": ask["seq"], "sound": name, "parts": parts}}), flush=True)
    else:
        names = [os.path.basename(p).removesuffix(".plist") for p in ask["prints"]]
        only = ask.get("only") or names
        for a, b in (("1", "2"), ("2", "1")):
            if a in names and b in names and a in only:
                print(json.dumps({{"seq": ask["seq"], "sound": a, "in": b, "parts": 2, "length": 12, "in_length": 12,
                                  "hits": [[0, 0, 0], [6, 6, 0]]}}), flush=True)
        print(json.dumps({{"seq": ask["seq"], "done": True}}), flush=True)
'''


@pytest.fixture
def helper(tmp_path, monkeypatch):
    path = tmp_path / "fake-songid"
    path.write_text(FAKE.format(python=sys.executable))
    path.chmod(0o755)
    monkeypatch.setenv("SOUND_CACHE_SONGID", str(path))
    return path


@pytest.fixture
def library(tmp_path, helper):
    """Three sounds: 1 and 2 are the same recording, 2 has a note and 3 is somewhere else."""
    from sound_vault.ui.view_model import LibraryViewModel

    for number, audio in ((1, "loud.m4a"), (2, "loud.m4a"), (3, "quiet.m4a")):
        folder = tmp_path / "vault" / "sounds" / f"{number} - s"
        folder.mkdir(parents=True)
        (folder / audio).write_bytes(b"audio")
        (folder / "metadata.json").write_text(json.dumps({
            "tiktok_music_id": str(number), "tiktok_visible_title": f"sound {number}", "packaged_at": f"2026-01-0{number}",
            "user_notes": "for the intro" if number == 2 else "", "paths": {"folder": str(folder), "audio": str(folder / audio)},
        }))
    vm = LibraryViewModel(
        vault_root=tmp_path / "vault", index_path=tmp_path / "data" / "i.sqlite3", inbox_path=tmp_path / "i.jsonl",
        load_sidecars=False, sidecar_mode="summary",
    )
    vm.rebuild_index()
    yield vm
    vm.close()


def _part(at, *titles, offset=None, skew=0.0):
    return {"at": at, "songs": [{"title": t, "artist": "A", "offset": at if offset is None else offset, "skew": skew} for t in titles]}


def test_a_song_needs_more_than_one_place():
    assert song_from_parts([]) is None
    assert song_from_parts([_part(0, "X"), {"at": 6, "error": "offline"}]) is None  # ask again later
    assert song_from_parts([_part(0), _part(6)]) == {"match": "none"}
    assert song_from_parts([_part(0, "X", offset=62), _part(6, "X", offset=68)])["match"] == "full"
    assert song_from_parts([_part(0, "X", offset=62), _part(6, "X", offset=68)])["starts_at"] == 62
    assert song_from_parts([_part(0, "X"), _part(6, "X"), _part(12)])["match"] == "part"
    assert song_from_parts([_part(0, "X"), _part(6), _part(12)])["match"] == "maybe"
    assert song_from_parts([_part(0, "X")])["match"] == "full"  # a short sound has one part
    assert song_from_parts([_part(0, "X", skew=0.04), _part(6, "X", skew=0.04)])["speed"] == 0.04


def test_how_two_sounds_relate():
    def pair(length, in_length, hits, parts):
        return relation({"sound": "a", "in": "b", "parts": parts, "length": length, "in_length": in_length, "hits": hits})

    assert pair(18, 18.4, [[0, 0.1, 0], [6, 6.1, 0], [12, 12.1, 0]], 3).kind == "same"
    cut = pair(12, 60, [[0, 20, 0], [6, 26, 0]], 2)
    assert (cut.kind, cut.shift) == ("cut", 20)
    assert pair(60, 60, [[0, 30, 0], [6, 36, 0]], 10).kind == "shares"
    assert pair(12, 12, [[0, 0, 0.04], [6, 6.2, 0.04]], 2).kind == "shares"  # sped up: not a copy


def test_copies_must_find_each_other():
    both = [Relation("a", "b", "same", 1), Relation("b", "a", "same", 1)]
    assert same_groups(both) == [["a", "b"]]
    assert same_groups([*both, Relation("c", "a", "same", 1), Relation("a", "c", "cut", 1)]) == [["a", "b"]]


def test_the_helper_starts_again_after_it_stops(tmp_path, helper):
    client = SongID()
    with pytest.raises(SongIDError):
        client.read(Path("die.m4a"))
    assert client.read(Path("loud.m4a"), ask=True)["parts"][0]["songs"][0]["title"] == "Loud"
    client.close()
    with pytest.raises(SongIDError):
        client.read(Path("loud.m4a"))


def test_a_sound_is_read_once_and_its_song_is_kept(library):
    assert library.sounds_to_read(name_songs=False) == [("3", True, False), ("2", True, False), ("1", True, False)]
    assert library.read_sound("1", name_song=True)["match"] == "full"
    assert library.sounds_to_read(name_songs=True) == [("3", True, True), ("2", True, True)]
    saved = json.loads((library.db.get("1").folder_path / "metadata.json").read_text())["shazam"]
    assert (saved["title"], saved["starts_at"]) == ("Loud", 30)
    assert [r.music_id for r in library.search("", media_filter="has_song")] == ["1"]
    assert [r.music_id for r in library.search("loud")] == ["1"]


def test_copies_are_found_and_one_is_kept(library, monkeypatch):
    monkeypatch.setattr("sound_vault.ui.view_model.likeness", lambda a, b, shift: 0.9)
    for music_id in ("1", "2", "3"):
        library.read_sound(music_id)
    assert library.compare_prints() == 2
    [group] = library.duplicate_review_groups()
    assert [c["music_id"] for c in group.candidates] == ["1", "2"]
    assert [(r.other, r.kind) for r in library.related_sounds("1")] == [("2", "same")]

    library.toggle_favorite("2")
    collection = library.create_library_bin("Edits")
    library.add_to_library_bin(collection.id, "2")
    folder = library.db.get("2").folder_path
    undo = library.keep_one(group_id=group.group_id, keep="1", others=["2"])
    assert not folder.exists() and library.db.get("2") is None
    assert "1" in library.favorite_music_ids() and "1" in library.library_bin_music_ids(collection.id)
    assert library.db.get("1").user_notes == "for the intro"
    assert library.duplicate_review_groups() == [] and library.related_sounds("1") == []

    library.undo_keep_one(undo)
    assert folder.exists() and library.db.get("2").user_notes == "for the intro"
    assert [g.group_id for g in library.duplicate_review_groups()] == [group.group_id]
    library.record_duplicate_decision(group_id=group.group_id, decision="not_duplicates")
    assert library.duplicate_review_groups() == []


def test_a_copy_without_its_audio_is_never_kept(library):
    next(library.db.get("1").folder_path.glob("*.m4a")).unlink()
    with pytest.raises(ValueError, match="no audio"):
        library.keep_one(group_id="g", keep="1", others=["2"])
    assert library.db.get("2").folder_path.exists()


def test_two_edits_of_one_sound_both_stay(tmp_path):
    path = tmp_path / "metadata.json"
    path.write_text("{}")

    def add(name):
        with update_json(path) as data:
            time.sleep(0.01)
            data[name] = True

    threads = [threading.Thread(target=add, args=(str(n),)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(read_json_lenient(path)) == 8


def test_a_note_typed_during_a_transcription_stays(library):
    record = library.db.get("3")

    def listen(_path):
        library.set_user_notes("3", "typed meanwhile")
        return {"text": "words"}

    assert library.transcribe_one("3", record.folder_path, record.local_audio_path, transcriber=listen)
    assert library.db.get("3").user_notes == "typed meanwhile"


def _reader(library, **options):
    pytest.importorskip("PySide6")
    from sound_vault.ui.desktop import _SoundReader

    return _SoundReader(library, **{"name_songs": True, "skip": set(), **options})


def test_the_reader_prints_names_and_compares(library, monkeypatch):
    monkeypatch.setattr("sound_vault.ui.view_model.likeness", lambda a, b, shift: 0.9)
    reader = _reader(library)
    reader.run()
    assert library.sounds_to_read(name_songs=True) == []
    assert len(library.duplicate_review_groups()) == 1
    # Nothing new: it does not compare the whole library again.
    monkeypatch.setattr(library, "compare_prints", lambda new: pytest.fail("compared again"))
    _reader(library).run()


def _slow_reader(library, monkeypatch, **options):
    """A reader that takes one sound at a time, and the list of what it asked for."""
    reader, asked = _reader(library, **options), []
    monkeypatch.setattr(type(reader), "MISSES_BEFORE_STOP", 1)
    monkeypatch.setattr(type(reader), "READERS", 1)
    monkeypatch.setattr(library, "compare_prints", lambda new: asked.append("compare"))
    return reader, asked


def test_prints_come_first_and_silence_stops_the_questions(library, monkeypatch):
    reader, asked = _slow_reader(library, monkeypatch)
    monkeypatch.setattr(library, "read_sound", lambda m, *, make_print, name_song: asked.append((m, "name" if name_song else "print")))
    reader.run()
    assert asked == [("3", "print"), ("2", "print"), ("1", "print"), "compare", ("3", "name")]
    assert reader.unanswered == 1


def test_new_sounds_do_not_wait_for_all_names(library, monkeypatch):
    reader, asked = _slow_reader(library, monkeypatch)

    def read(music_id, *, make_print, name_song):
        asked.append(music_id)
        reader.start_over = name_song  # a sound was saved while the first name was looked up
        return {"match": "none"}

    monkeypatch.setattr(library, "read_sound", read)
    reader.run()
    assert asked == ["3", "2", "1", "compare", "3"]


def test_a_new_sound_is_compared_with_the_rest(library, monkeypatch):
    monkeypatch.setattr("sound_vault.ui.view_model.likeness", lambda a, b, shift: 0.9)
    library.read_sound("1")
    library.read_sound("3")
    assert library.compare_prints() == 0
    library.read_sound("2")
    assert library.compare_prints({"2"}) == 2  # both ways
    assert [[c["music_id"] for c in g.candidates] for g in library.duplicate_review_groups()] == [["1", "2"]]
    assert library.compare_prints({"3"}) == 2  # the pairs of other sounds stay


def test_a_file_that_cannot_be_read_does_not_stop_the_rest(library):
    folder = library.db.get("2").folder_path
    (folder / "loud.m4a").rename(folder / "die.m4a")
    data = json.loads((folder / "metadata.json").read_text())
    data["paths"]["audio"] = str(folder / "die.m4a")
    (folder / "metadata.json").write_text(json.dumps(data))
    library.rebuild_index()
    skip = set()
    from sound_vault.ui.desktop import _SoundReader

    _SoundReader.READERS, before = 1, _SoundReader.READERS
    try:
        _reader(library, skip=skip).run()
    finally:
        _SoundReader.READERS = before
    assert skip == {"2"}
    assert [item[0] for item in library.sounds_to_read(name_songs=True)] == ["2"]
