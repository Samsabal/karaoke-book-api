"""Concurrent-source simulations use temporary XML only."""
from dataclasses import FrozenInstanceError
import hashlib
import os
from pathlib import Path

import pytest

from app.services import virtualdj_source as source
from app.services.importer import read_virtualdj_database


XML = b'<VirtualDJ_Database><Song FilePath="Y:\\a.mp3"><Infos PlayCount="12"/></Song></VirtualDJ_Database>'


@pytest.mark.parametrize('change', ['rewrite', 'replace', 'same_bytes_replace'])
def test_changes_during_read_are_rejected(tmp_path, monkeypatch, change):
    path = tmp_path / 'database.xml'
    path.write_bytes(XML)
    replacement = tmp_path / 'next.xml'
    replacement.write_bytes(XML if change == 'same_bytes_replace' else XML.replace(b'12', b'34'))
    original_open = Path.open
    original_stat = path.stat()

    class ChangingReader:
        def __enter__(self):
            self.file = original_open(path, 'rb')
            self.reads = 0
            return self

        def __exit__(self, *args):
            self.file.close()
            if change != 'rewrite':
                os.replace(replacement, path)
                os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

        def fileno(self):
            return self.file.fileno()

        def seek(self, offset):
            return self.file.seek(offset)

        def read(self):
            data = self.file.read()
            self.reads += 1
            if change == 'rewrite' and self.reads == 1:
                with original_open(path, 'wb') as writer:
                    writer.write(XML.replace(b'12', b'34'))
                os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            return data

    def opening(candidate, *args, **kwargs):
        return ChangingReader() if candidate == path else original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', opening)
    with pytest.raises(source.VirtualDJSourceError, match='changed during reading'):
        source.read_xml_snapshot(path)


def test_snapshot_bytes_are_immutable_and_shared_by_parser_and_hash(tmp_path):
    path = tmp_path / 'database.xml'
    path.write_bytes(XML)
    snapshot = source.read_xml_snapshot(path)
    path.write_bytes(XML.replace(b'12', b'99'))
    assert read_virtualdj_database(snapshot)[0]['play_count'] == 12
    assert snapshot.fingerprint()['sha256'] == hashlib.sha256(XML).hexdigest()
    assert snapshot.data == XML
    with pytest.raises(FrozenInstanceError):
        snapshot.data = b'changed'


def test_malformed_snapshot_fails_before_returning(tmp_path):
    path = tmp_path / 'database.xml'
    path.write_bytes(b'<VirtualDJ_Database>')
    with pytest.raises(source.VirtualDJSourceError, match='Invalid VirtualDJ XML'):
        source.read_xml_snapshot(path)
